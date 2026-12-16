from __future__ import annotations

import math
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.trading import (
    PaperTradingEngine,
    compute_technical_indicators,
    fetch_market_analysis,
    normalize_ticker_symbol,
)


def _clean_positive_series(values: Any) -> list[float] | None:
    if not isinstance(values, (list, tuple)):
        return None
    out: list[float] = []
    for x in values:
        if isinstance(x, bool) or x is None:
            return None
        try:
            fx = float(x)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fx) or fx <= 0.0:
            return None
        out.append(fx)
    return out


def compute_hurst_exponent(prices: list[float]) -> float:
    """Computes Rescaled Range (R/S) Hurst exponent (<0.45 mean-reverting, ~0.5 random walk, >0.55 trending)."""
    import numpy as np

    clean_vals: list[float] = []
    for p in prices or []:
        if isinstance(p, bool) or p is None:
            continue
        try:
            fp = float(p)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fp) and fp > 0.0:
            clean_vals.append(fp)

    arr = np.asarray(clean_vals, dtype=np.float64)
    if arr.size < 32:
        return 0.5
    rets = np.diff(np.log(np.maximum(arr, 1e-9)))
    max_lag = min(32, max(10, rets.size // 2))
    lags = [lag for lag in (4, 8, 12, 16, 24, 32) if lag < max_lag]
    if len(lags) < 2:
        return 0.5
    tau: list[float] = []
    valid_lags: list[int] = []
    for lag in lags:
        # Sub-window variance of lagged price differences (fast, stable R/S proxy)
        diffs = arr[lag:] - arr[:-lag]
        sd = float(np.std(diffs))
        if math.isfinite(sd) and sd > 1e-12:
            tau.append(math.sqrt(sd))
            valid_lags.append(lag)
    if len(valid_lags) < 2:
        return 0.5
    try:
        poly = np.polyfit(np.log(valid_lags), np.log(tau), 1)
        h_est = float(poly[0] * 2.0)
    except Exception:
        return 0.5
    if not math.isfinite(h_est):
        return 0.5
    return round(max(0.1, min(0.92, h_est)), 3)


def compute_institutional_quant_forecast(
    symbol: str,
    closes_1d: list[float],
    highs_1d: list[float],
    lows_1d: list[float],
    *,
    volumes_1d: list[float] | None = None,
    closes_1h: list[float] | None = None,
    horizon_days: int = 21,
    capital_usd: float = 10000.0,
    risk_percent: float = 1.5,
) -> dict[str, Any]:
    """
    Institutional quantitative forecasting & tail-risk engine using pure vectorized NumPy:
    - Hurst Exponent regime detection (trend vs mean-reversion)
    - EWMA conditional volatility (lambda=0.94) + Parkinson High-Low estimator
    - AR(3) Ridge regression + EMA momentum + RSI/Bollinger mean-reversion ensemble
    - 2,500-path block-bootstrap Monte Carlo preserving fat tails -> VaR95, CVaR95, CVaR99, Half-Kelly
    """
    import numpy as np

    clean_c = _clean_positive_series(closes_1d)
    if clean_c is None or len(clean_c) < 35:
        return {
            "ok": False,
            "error": "Se requieren al menos 35 velas diarias positivas y finitas para modelado cuantitativo robusto.",
        }
    clean_h = _clean_positive_series(highs_1d)
    clean_l = _clean_positive_series(lows_1d)
    if clean_h is None or clean_l is None or len(clean_h) != len(clean_c) or len(clean_l) != len(clean_c):
        return {
            "ok": False,
            "error": "Las series `highs_1d` y `lows_1d` deben tener valores positivos finitos y la misma longitud que `closes_1d`.",
        }
    if isinstance(capital_usd, bool) or not math.isfinite(float(capital_usd)) or float(capital_usd) <= 0.0:
        return {"ok": False, "error": "El parámetro `capital_usd` debe ser un número finito positivo."}
    if isinstance(risk_percent, bool) or not math.isfinite(float(risk_percent)) or float(risk_percent) <= 0.0:
        return {"ok": False, "error": "El parámetro `risk_percent` debe ser un porcentaje finito positivo."}

    sym = normalize_ticker_symbol(symbol)
    try:
        h_days = max(5, min(90, int(horizon_days)))
    except (TypeError, ValueError):
        h_days = 21
    c = np.asarray(clean_c, dtype=np.float64)
    h_raw = np.asarray(clean_h, dtype=np.float64)
    lo_raw = np.asarray(clean_l, dtype=np.float64)
    h = np.maximum(h_raw, lo_raw)
    lo = np.minimum(h_raw, lo_raw)
    last_px = float(c[-1])

    ind_1d = compute_technical_indicators(clean_c, h.tolist(), lo.tolist(), volumes_1d)
    clean_1h = _clean_positive_series(closes_1h) if closes_1h is not None else None
    ind_1h = (
        compute_technical_indicators(
            clean_1h,
            [x * 1.005 for x in clean_1h],
            [x * 0.995 for x in clean_1h],
        )
        if clean_1h and len(clean_1h) >= 35
        else None
    )

    rets = np.diff(np.log(np.maximum(c, 1e-9)))
    n_ret = int(rets.size)
    mu_hist = float(np.mean(rets))
    vol_hist = float(np.std(rets, ddof=1)) if n_ret > 1 else 0.02

    # EWMA conditional volatility (RiskMetrics lambda=0.94)
    lam = 0.94
    ewma_var = float(vol_hist ** 2)
    for r in rets:
        ewma_var = lam * ewma_var + (1.0 - lam) * float(r * r)
    ewma_vol_daily = max(1e-4, math.sqrt(ewma_var))

    # Parkinson High-Low daily volatility estimator
    hl_ratio = np.log(np.maximum(h[-20:], 1e-9) / np.maximum(lo[-20:], 1e-9))
    parkinson_vol_daily = max(1e-4, math.sqrt(float(np.mean(hl_ratio ** 2)) / (4.0 * math.log(2.0))))
    blended_vol_daily = 0.65 * ewma_vol_daily + 0.35 * parkinson_vol_daily
    ann_vol_pct = round(blended_vol_daily * math.sqrt(252.0) * 100.0, 2)

    vol_ratio = ewma_vol_daily / max(vol_hist, 1e-6)
    if vol_ratio < 0.78:
        vol_regime = "COMPRESIÓN / SQUEEZE"
    elif vol_ratio > 1.28:
        vol_regime = "EXPANSIÓN / ALTA VOLATILIDAD"
    else:
        vol_regime = "VOLATILIDAD NORMAL"

    # Skewness & Excess Kurtosis (guard zero-variance flat series)
    if n_ret >= 10 and vol_hist > 1e-12:
        z_ret = (rets - mu_hist) / vol_hist
        skewness = round(float(np.mean(z_ret ** 3)), 3)
        excess_kurtosis = round(float(np.mean(z_ret ** 4)) - 3.0, 3)
    else:
        skewness = 0.0
        excess_kurtosis = 0.0

    # Hurst Exponent & Structural Dynamics
    hurst = compute_hurst_exponent(clean_c)
    if hurst >= 0.57:
        dynamics = "PERSISTENT_TREND"
    elif hurst <= 0.43:
        dynamics = "MEAN_REVERTING"
    else:
        dynamics = "MIXED_RANDOM_WALK"

    # AR(3) Ridge prediction on returns
    ar_pred = 0.0
    if n_ret >= 20 and vol_hist > 1e-12:
        x_mat = np.column_stack([rets[2:-1], rets[1:-2], rets[:-3], np.ones(n_ret - 3)])
        y_vec = rets[3:]
        # Ridge penalty on linear system
        reg = np.eye(4) * 1e-4
        reg[3, 3] = 0.0
        try:
            coef = np.linalg.solve(x_mat.T @ x_mat + reg, x_mat.T @ y_vec)
            latest_vec = np.array([rets[-1], rets[-2], rets[-3], 1.0])
            raw_ar = float(latest_vec @ coef)
            if math.isfinite(raw_ar):
                ar_pred = float(np.clip(raw_ar, -0.02, 0.02))
        except np.linalg.LinAlgError:
            ar_pred = 0.0

    ema_slope = ((ind_1d["ema_9"] - ind_1d["ema_21"]) / max(ind_1d["ema_21"], 1e-9)) * 0.08
    bb_mid = float((ind_1d["bollinger_upper"] + ind_1d["bollinger_lower"]) / 2.0)
    bb_half = max((ind_1d["bollinger_upper"] - ind_1d["bollinger_lower"]) / 2.0, 1e-9)
    z_pos = (last_px - bb_mid) / bb_half
    mean_rev_signal = -z_pos * blended_vol_daily * 0.25

    w_trend = max(0.2, min(0.8, (hurst - 0.25) / 0.55))
    w_rev = 1.0 - w_trend
    ensemble_daily_drift = float(
        np.clip(
            w_trend * (0.55 * ema_slope + 0.45 * ar_pred) + w_rev * mean_rev_signal + 0.2 * mu_hist,
            -0.015,
            0.015,
        )
    )

    # 2,500-path Block-Bootstrap Monte Carlo (block=3 preserves volatility clustering & fat tails)
    seed = int((abs(last_px) * 100.0) + len(closes_1d) * 31) % (2**31 - 1)
    rng = np.random.default_rng(seed)
    n_paths = 2500
    block_len = 3
    n_blocks = int(math.ceil(h_days / block_len))
    max_start = max(1, n_ret - block_len)
    starts = rng.integers(0, max_start, size=(n_paths, n_blocks))
    offsets = np.arange(block_len)[None, None, :]
    sampled_blocks = rets[starts[..., None] + offsets].reshape(n_paths, n_blocks * block_len)[:, :h_days]

    # Adjust location gently toward ensemble drift and scale volatility toward blended EWMA/Parkinson
    scale = min(1.8, max(0.65, blended_vol_daily / max(vol_hist, 1e-6)))
    sim_rets = (sampled_blocks - mu_hist) * scale + ensemble_daily_drift
    cum_log = np.cumsum(sim_rets, axis=1)
    paths = last_px * np.exp(cum_log)
    terminal = paths[:, -1]
    term_ret_pct = ((terminal / last_px) - 1.0) * 100.0

    peaks = np.maximum.accumulate(np.hstack([np.full((n_paths, 1), last_px), paths]), axis=1)
    drawdowns = ((paths / np.maximum(peaks[:, 1:], 1e-9)) - 1.0) * 100.0
    max_dds = np.min(drawdowns, axis=1)

    p15, p35, p50, p65, p85 = [float(x) for x in np.percentile(terminal, [15, 35, 50, 65, 85])]
    var_95_ret = float(np.percentile(term_ret_pct, 5))
    tail_5 = term_ret_pct[term_ret_pct <= var_95_ret]
    cvar_95_pct = round(float(np.mean(tail_5)) if tail_5.size else var_95_ret, 2)
    var_99_ret = float(np.percentile(term_ret_pct, 1))
    tail_1 = term_ret_pct[term_ret_pct <= var_99_ret]
    cvar_99_pct = round(float(np.mean(tail_1)) if tail_1.size else var_99_ret, 2)

    atr = max(float(ind_1d.get("atr_14") or (last_px * blended_vol_daily)), last_px * 0.005)
    stop_loss = round(max(0.01, last_px - 1.8 * atr), 4)
    take_profit_1 = round(max(last_px + 2.0 * atr, p65), 4)
    take_profit_2 = round(max(last_px + 3.2 * atr, p85), 4)

    hit_tp = np.any(paths >= take_profit_1, axis=1)
    hit_sl = np.any(paths <= stop_loss, axis=1)
    first_tp = np.where(hit_tp, np.argmax(paths >= take_profit_1, axis=1), h_days + 1)
    first_sl = np.where(hit_sl, np.argmax(paths <= stop_loss, axis=1), h_days + 1)
    prob_tp_before_sl = round(float(np.mean(first_tp < first_sl) * 100.0), 1)
    prob_upside = round(float(np.mean(terminal > last_px) * 100.0), 1)
    exp_ret_pct = round(float(np.mean(term_ret_pct)), 2)

    # Half-Kelly position sizing bounded by risk_percent & 25% cap
    rr_ratio = (take_profit_1 - last_px) / max(last_px - stop_loss, 1e-9)
    p_win = prob_upside / 100.0
    raw_kelly = p_win - ((1.0 - p_win) / max(rr_ratio, 0.25))
    half_kelly_pct = round(max(0.0, min(25.0, raw_kelly * 50.0)), 2)
    risk_capped_usd = float(capital_usd) * (max(0.25, float(risk_percent)) / 100.0) / max((last_px - stop_loss) / last_px, 0.005)
    recommended_usd = round(min(float(capital_usd) * (max(half_kelly_pct, 2.0) / 100.0), risk_capped_usd, float(capital_usd) * 0.25), 2)

    conv_score = int(round(max(-100, min(100, (prob_upside - 50.0) * 1.8 + (exp_ret_pct * 1.4) + (10.0 if ind_1h and str(ind_1h.get("trend", "")).lower() == "alcista" else 0.0)))))
    if conv_score >= 35 and cvar_95_pct > -28.0:
        verdict = "COMPRAR FUERTE (CUANTITATIVO)"
    elif conv_score >= 15:
        verdict = "ACUMULAR CON GESTIÓN DE COLA"
    elif conv_score <= -25:
        verdict = "COBERTURA / REDUCIR EXPOSICIÓN"
    else:
        verdict = "MANTENER / ESPERAR CONFIRMACIÓN"

    scenarios = {
        "bull_breakout_p85": {
            "target_price": round(p85, 4),
            "return_pct": round(((p85 / last_px) - 1.0) * 100.0, 2),
            "probability_pct": 25.0,
            "trigger": f"Cierre sostenido sobre resistencia {round(ind_1d['resistance_recent'], 4)} con volumen creciente.",
        },
        "base_trajectory_p50": {
            "target_price": round(p50, 4),
            "return_pct": round(((p50 / last_px) - 1.0) * 100.0, 2),
            "probability_pct": 45.0,
            "band_p35_p65": [round(p35, 4), round(p65, 4)],
        },
        "range_consolidation": {
            "band_low": round(ind_1d["support_recent"], 4),
            "band_high": round(ind_1d["resistance_recent"], 4),
            "probability_pct": 20.0,
        },
        "tail_stress_cvar95": {
            "price_p15": round(p15, 4),
            "var_95_pct": round(var_95_ret, 2),
            "cvar_95_pct": cvar_95_pct,
            "cvar_99_pct": cvar_99_pct,
            "probability_pct": 10.0,
        },
    }

    return {
        "ok": True,
        "symbol": sym,
        "horizon_days": h_days,
        "last_price": round(last_px, 4),
        "strategic_verdict": verdict,
        "conviction_score": conv_score,
        "hurst_exponent": hurst,
        "market_dynamics": dynamics,
        "volatility_regime": vol_regime,
        "annualized_volatility_pct": ann_vol_pct,
        "distribution_stats": {
            "skewness": skewness,
            "excess_kurtosis": excess_kurtosis,
            "ewma_daily_vol_pct": round(ewma_vol_daily * 100.0, 3),
            "parkinson_daily_vol_pct": round(parkinson_vol_daily * 100.0, 3),
        },
        "tail_risk": {
            "var_95_pct": round(var_95_ret, 2),
            "cvar_95_pct": cvar_95_pct,
            "cvar_99_pct": cvar_99_pct,
            "max_expected_drawdown_pct": round(float(np.percentile(max_dds, 15)), 2),
        },
        "probabilities": {
            "prob_upside_pct": prob_upside,
            "prob_hit_tp1_before_sl_pct": prob_tp_before_sl,
            "expected_return_pct": exp_ret_pct,
        },
        "position_plan": {
            "entry_price": round(last_px, 4),
            "stop_loss": stop_loss,
            "take_profit_1": take_profit_1,
            "take_profit_2": take_profit_2,
            "rr_ratio": round(rr_ratio, 2),
            "half_kelly_pct": half_kelly_pct,
            "recommended_position_usd": recommended_usd,
        },
        "scenarios": scenarios,
    }


def register_quant_forecaster_tool(
    registry: InMemoryToolRegistry,
    *,
    paper_engine: PaperTradingEngine | None = None,
) -> None:
    def quant_forecast_handler(args: dict[str, Any]) -> dict[str, Any]:
        sym = str(args.get("symbol") or "BTC-USD")
        try:
            horizon_days = int(args.get("horizon_days") or 21)
            default_cap = float(paper_engine.report().get("cash_usd", 10000.0)) if paper_engine else 10000.0
            cap = float(args.get("capital_usd") if args.get("capital_usd") is not None else (default_cap or 10000.0))
            risk_pct = float(args.get("risk_percent") if args.get("risk_percent") is not None else 1.5)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Parámetros numéricos inválidos en pronóstico cuantitativo."}

        closes_ov = args.get("closes_1d")
        if closes_ov is not None:
            c1d = _clean_positive_series(closes_ov)
            if c1d is None:
                return {"ok": False, "error": "La serie `closes_1d` contiene valores inválidos o no positivos."}
            h1d_raw = args.get("highs_1d")
            l1d_raw = args.get("lows_1d")
            h1d = _clean_positive_series(h1d_raw) if h1d_raw is not None else [x * 1.01 for x in c1d]
            l1d = _clean_positive_series(l1d_raw) if l1d_raw is not None else [x * 0.99 for x in c1d]
            if h1d is None or l1d is None:
                return {"ok": False, "error": "Las series `highs_1d` o `lows_1d` contienen valores inválidos."}
            c1h_raw = args.get("closes_1h")
            c1h = _clean_positive_series(c1h_raw) if c1h_raw is not None else None
        else:
            d1 = fetch_market_analysis(sym, interval="1d", range_period="6mo")
            if not d1.get("ok"):
                return d1
            d1h = fetch_market_analysis(sym, interval="1h", range_period="1mo")
            c1d, h1d, l1d = d1["closes"], d1["highs"], d1["lows"]
            c1h = d1h.get("closes") if d1h.get("ok") else None

        res = compute_institutional_quant_forecast(
            sym,
            c1d,
            h1d,
            l1d,
            closes_1h=c1h,
            horizon_days=horizon_days,
            capital_usd=cap,
            risk_percent=risk_pct,
        )
        if bool(args.get("auto_execute_paper")) and paper_engine is not None and res.get("ok"):
            if int(res["conviction_score"]) >= 25:
                amt = float(res["position_plan"]["recommended_position_usd"])
                if amt >= 10.0:
                    res["paper_execution"] = paper_engine.execute_paper_order(
                        symbol=res["symbol"],
                        side="BUY",
                        usd_amount=amt,
                        price=float(res["entry_price"] if "entry_price" in res else res["last_price"]),
                        stop_loss=float(res["position_plan"]["stop_loss"]),
                    )
        return res

    def verify_quant(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and "tail_risk" in out and "hurst_exponent" in out
        return VerificationResult(
            verified=ok,
            strategy="institutional_quant_cvar_forecast",
            evidence={
                "symbol": (out or {}).get("symbol"),
                "verdict": (out or {}).get("strategic_verdict"),
                "hurst": (out or {}).get("hurst_exponent"),
                "cvar_95_pct": ((out or {}).get("tail_risk") or {}).get("cvar_95_pct"),
            },
        )

    registry.register(
        ToolSpec(
            name="forecast_market_regime_and_risk",
            description=(
                "Motor cuantitativo predictivo institucional: exponente de Hurst, volatilidad EWMA/Parkinson, "
                "ensamble AR(3)+Momentum+Reversión, 2500 simulaciones Block-Bootstrap con colas pesadas, "
                "VaR/CVaR 95%-99%, Half-Kelly y 4 escenarios ponderados."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["market_forecast", "paper_trading_optional"],
            verification_strategy="institutional_quant_cvar_forecast",
            parameters_schema={
                "symbol": "string",
                "horizon_days": "integer",
                "capital_usd": "number",
                "risk_percent": "number",
                "auto_execute_paper": "boolean",
            },
        ),
        quant_forecast_handler,
        verify_quant,
    )
