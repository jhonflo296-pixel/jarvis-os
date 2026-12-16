from __future__ import annotations

import csv
import math
import re
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry

_POS_SENTIMENT = {
    "alcista", "sube", "subiendo", "crecimiento", "récord", "record", "ganancia", "supera", "adopción",
    "liquidez", "fuerte", "acuerdo", "expansión", "rentable", "solidez", "bullish", "surge", "beat", "growth",
}
_NEG_SENTIMENT = {
    "bajista", "cae", "caída", "pérdida", "perdida", "riesgo", "fraude", "colapso", "recesión", "deuda",
    "demanda", "multa", "inflación", "desplome", "bearish", "crash", "miss", "default", "downgrade", "slump",
}


def _benford_expected(d: int) -> float:
    return math.log10(1.0 + (1.0 / d))


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def detect_fraud_and_anomalies(amounts: list[float]) -> dict[str, Any]:
    """Analyzes financial amounts with Benford's Law First-Digit Chi-Square + Robust MAD Z-score outliers."""
    import numpy as np

    raw_items = amounts if isinstance(amounts, (list, tuple)) else []
    clean: list[float] = []
    for x in raw_items:
        fx = _finite_float(x)
        if fx is not None and abs(fx) > 0.0:
            clean.append(abs(fx))
    n = len(clean)
    if n < 8:
        return {"ok": False, "error": "Se requieren al menos 8 importes positivos finitos para auditoría de fraude Benford/MAD."}

    arr = np.asarray(clean, dtype=np.float64)
    med = float(np.median(arr))
    mad = float(np.median(np.abs(arr - med)))
    scale = max(1.4826 * mad, float(np.std(arr)) * 0.2, 1e-6)
    z_scores = np.abs(arr - med) / scale
    flagged = [int(i) for i in np.where(z_scores > 3.5)[0]]

    first_digits = {d: 0 for d in range(1, 10)}
    round_spikes = 0
    for v in clean:
        s = f"{v:.8g}".lstrip("0.")
        if s and s[0].isdigit() and s[0] != "0":
            first_digits[int(s[0])] += 1
        if v >= 100.0 and abs(v - round(v, -2)) < 1e-6:
            round_spikes += 1

    chi2 = 0.0
    for d in range(1, 10):
        exp_c = _benford_expected(d) * n
        obs_c = float(first_digits[d])
        chi2 += ((obs_c - exp_c) ** 2) / max(exp_c, 1e-6)

    round_ratio = round_spikes / n
    benford_alert = n >= 20 and chi2 > 15.51  # p < 0.05 threshold for df=8
    risk_score = min(100.0, round((len(flagged) / n) * 180.0 + (min(40.0, chi2) if n >= 20 else 0.0) + (round_ratio * 25.0), 1))

    return {
        "ok": True,
        "mode": "fraud_detection",
        "records_analyzed": n,
        "fraud_risk_score": risk_score,
        "risk_level": "ALTO" if risk_score >= 55 else ("MODERADO" if risk_score >= 25 else "BAJO"),
        "benford_chi2": round(chi2, 3),
        "benford_deviation_alert": benford_alert,
        "outlier_count": len(flagged),
        "flagged_indices": flagged[:15],
        "round_number_ratio_pct": round(round_ratio * 100.0, 2),
    }


def forecast_demand_holt(series: list[float], horizon_periods: int = 6) -> dict[str, Any]:
    """Double Exponential Smoothing (Holt level+trend) with RMSE backtest and 90% forecast intervals."""
    import numpy as np

    raw_series = series if isinstance(series, (list, tuple)) else []
    clean_series: list[float] = []
    for v in raw_series:
        fv = _finite_float(v)
        if fv is None:
            return {"ok": False, "error": "La serie de demanda contiene valores no numéricos o no finitos."}
        clean_series.append(fv)
    if len(clean_series) < 6:
        return {"ok": False, "error": "Se requieren al menos 6 periodos históricos válidos para pronóstico de demanda."}

    y = np.asarray(clean_series, dtype=np.float64)
    alpha, beta = 0.45, 0.25
    level = float(y[0])
    trend = float(y[1] - y[0])
    fitted = [level]
    errors: list[float] = []

    for i in range(1, len(y)):
        pred = level + trend
        errors.append(float(y[i] - pred))
        prev_level = level
        level = alpha * float(y[i]) + (1.0 - alpha) * pred
        trend = beta * (level - prev_level) + (1.0 - beta) * trend
        fitted.append(pred)

    rmse = float(np.sqrt(np.mean(np.square(errors)))) if errors else 0.0
    try:
        h = max(1, min(36, int(horizon_periods)))
    except (TypeError, ValueError):
        h = 6
    forecasts: list[dict[str, float]] = []
    for step in range(1, h + 1):
        pt = level + step * trend
        band = 1.645 * rmse * math.sqrt(step)
        forecasts.append({
            "period_ahead": step,
            "forecast": round(pt, 3),
            "ci90_low": round(max(0.0, pt - band), 3),
            "ci90_high": round(pt + band, 3),
        })

    return {
        "ok": True,
        "mode": "demand_forecast",
        "history_len": len(series),
        "current_level": round(level, 3),
        "trend_per_period": round(trend, 3),
        "backtest_rmse": round(rmse, 3),
        "forecasts": forecasts,
    }


def analyze_market_sentiment(texts: list[str]) -> dict[str, Any]:
    raw_texts = [texts] if isinstance(texts, str) else (texts if isinstance(texts, (list, tuple)) else [])
    clean_texts = [str(t).strip() for t in raw_texts if t is not None and str(t).strip()]
    if not clean_texts:
        return {"ok": False, "error": "Se requieren textos o titulares no vacíos para analizar sentimiento."}
    scores: list[float] = []
    pos_hits: list[str] = []
    neg_hits: list[str] = []
    for txt in clean_texts:
        toks = re.findall(r"[a-záéíóúñ]+", txt.lower())
        p = [t for t in toks if t in _POS_SENTIMENT]
        n = [t for t in toks if t in _NEG_SENTIMENT]
        pos_hits.extend(p)
        neg_hits.extend(n)
        tot = len(p) + len(n)
        scores.append(((len(p) - len(n)) / tot) if tot > 0 else 0.0)
    avg = round(sum(scores) / len(scores), 3)
    regime = "ALCISTA" if avg >= 0.2 else ("BAJISTA" if avg <= -0.2 else "NEUTRAL")
    return {
        "ok": True,
        "mode": "sentiment",
        "items_analyzed": len(clean_texts),
        "sentiment_score": avg,
        "regime": regime,
        "positive_signals": sorted(set(pos_hits))[:10],
        "negative_signals": sorted(set(neg_hits))[:10],
    }


def analyze_competitors_bi(competitors: list[dict[str, Any]]) -> dict[str, Any]:
    valid_comps = [c for c in (competitors if isinstance(competitors, list) else []) if isinstance(c, dict)]
    if not valid_comps:
        return {"ok": False, "error": "Se requiere lista de competidores válidos con métricas (`name`, `price_score`, `quality`, `growth`, `moat`, `risk`)."}
    ranked: list[dict[str, Any]] = []
    for idx, comp in enumerate(valid_comps, start=1):
        name = str(comp.get("name") or f"Competidor {idx}").strip() or f"Competidor {idx}"
        q = _finite_float(comp.get("quality", 5))
        g = _finite_float(comp.get("growth", 5))
        m = _finite_float(comp.get("moat", 5))
        p = _finite_float(comp.get("price_score", 5))
        r = _finite_float(comp.get("risk", 2))
        score = (
            (5.0 if q is None else q) * 0.30
            + (5.0 if g is None else g) * 0.25
            + (5.0 if m is None else m) * 0.25
            + (5.0 if p is None else p) * 0.20
            - (2.0 if r is None else r) * 0.15
        )
        ranked.append({"name": name, "bi_score": round(score, 2), "metrics": comp})
    ranked.sort(key=lambda x: x["bi_score"], reverse=True)
    return {
        "ok": True,
        "mode": "competitor_bi",
        "leader": ranked[0]["name"],
        "ranking": ranked,
    }


def register_business_intel_tool(registry: InMemoryToolRegistry, *, sandbox: PathSandbox) -> None:
    def bi_handler(args: dict[str, Any]) -> dict[str, Any]:
        mode = str(args.get("mode") or "fraud_detection").strip().lower()
        if mode == "fraud_detection":
            raw_amts = args.get("amounts")
            amounts = list(raw_amts) if isinstance(raw_amts, (list, tuple)) else []
            raw_file = str(args.get("file_path") or "").strip()
            col = str(args.get("amount_column") or "amount").strip()
            if not amounts and raw_file:
                safe_p = sandbox.validate(raw_file)
                if not safe_p.is_file():
                    return {"ok": False, "mode": "fraud_detection", "error": f"No existe el archivo CSV: '{safe_p}'."}
                with safe_p.open("r", encoding="utf-8", errors="replace", newline="") as fh:
                    for row in csv.DictReader(fh):
                        val = _finite_float(row.get(col))
                        if val is not None:
                            amounts.append(val)
            return detect_fraud_and_anomalies(amounts)
        if mode == "demand_forecast":
            raw_ser = args.get("series")
            if not isinstance(raw_ser, (list, tuple)):
                return {"ok": False, "mode": "demand_forecast", "error": "Se requiere una lista numérica en 'series'."}
            try:
                horizon_v = int(args.get("horizon_periods") or 6)
            except (TypeError, ValueError):
                horizon_v = 6
            return forecast_demand_holt(series=list(raw_ser), horizon_periods=horizon_v)
        if mode == "sentiment":
            raw_t = args.get("texts")
            texts_in = [raw_t] if isinstance(raw_t, str) else (list(raw_t) if isinstance(raw_t, (list, tuple)) else [])
            return analyze_market_sentiment(texts_in)
        if mode == "competitor_bi":
            raw_c = args.get("competitors")
            return analyze_competitors_bi(list(raw_c) if isinstance(raw_c, list) else [])
        return {"ok": False, "error": f"Modo de inteligencia comercial no soportado: {mode}"}

    def verify_bi(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="business_fraud_intel_verified",
            evidence={"mode": (out or {}).get("mode"), "ok": ok},
        )

    registry.register(
        ToolSpec(
            name="run_business_and_fraud_intel",
            description=(
                "Inteligencia financiera y comercial avanzada: detección de fraude (Ley de Benford Chi² + MAD), "
                "pronóstico de demanda (`Holt Double Exponential`), análisis de sentimiento y benchmarking de competidores."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="business_fraud_intel_verified",
            parameters_schema={
                "mode": "string",
                "amounts": "array",
                "file_path": "string",
                "amount_column": "string",
                "series": "array",
                "horizon_periods": "integer",
                "texts": "array",
                "competitors": "array",
            },
        ),
        bi_handler,
        verify_bi,
    )
