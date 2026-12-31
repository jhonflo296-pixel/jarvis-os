from __future__ import annotations

import concurrent.futures
import json
import math
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.core.http_lazy import LazyHttpxClient
from jarvis.tools.registry import InMemoryToolRegistry

_MARKET_HTTP = LazyHttpxClient(
    lambda: httpx.Client(
        timeout=6.5,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        limits=httpx.Limits(max_keepalive_connections=16, max_connections=24),
    )
)
_MARKET_CACHE_TTL_S = 20.0
_MARKET_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
_MARKET_CACHE_LOCK = threading.Lock()


def clear_market_cache() -> None:
    with _MARKET_CACHE_LOCK:
        _MARKET_CACHE.clear()

SYMBOL_ALIASES: dict[str, str] = {
    "btc": "BTC-USD",
    "bitcoin": "BTC-USD",
    "eth": "ETH-USD",
    "ethereum": "ETH-USD",
    "sol": "SOL-USD",
    "solana": "SOL-USD",
    "xrp": "XRP-USD",
    "oro": "GC=F",
    "gold": "GC=F",
    "xauusd": "GC=F",
    "plata": "SI=F",
    "eurusd": "EURUSD=X",
    "gbpusd": "GBPUSD=X",
    "usdjpy": "USDJPY=X",
    "sp500": "^GSPC",
    "s&p500": "^GSPC",
    "nasdaq": "^IXIC",
    "nvda": "NVDA",
    "aapl": "AAPL",
    "apple": "AAPL",
    "msft": "MSFT",
    "microsoft": "MSFT",
    "tsla": "TSLA",
    "tesla": "TSLA",
    "amzn": "AMZN",
    "googl": "GOOGL",
}


def normalize_ticker_symbol(raw_symbol: str) -> str:
    clean = (raw_symbol or "").strip()
    low = clean.lower().replace("/", "").replace(" ", "")
    if low in SYMBOL_ALIASES:
        return SYMBOL_ALIASES[low]
    return clean.upper()


def _safe_finite_float(value: Any, default: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _sanitize_close_series(closes: Any, *, min_len: int = 30) -> np.ndarray:
    """Filters out None/NaN/Inf/non-positive closes and enforces minimum valid sample length."""
    if not isinstance(closes, (list, tuple, np.ndarray)):
        raise ValueError(f"Se requieren al menos {min_len} velas de cierre finitas y positivas.")
    clean: list[float] = []
    for raw in closes:
        if raw is None:
            continue
        try:
            fv = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fv) and fv > 0.0:
            clean.append(fv)
    if len(clean) < min_len:
        raise ValueError(f"Se requieren al menos {min_len} velas de cierre finitas y positivas (recibidas: {len(clean)}).")
    return np.asarray(clean, dtype=np.float64)


def _sanitize_ohlcv_series(
    closes: Any,
    highs: Any,
    lows: Any,
    volumes: Any = None,
    *,
    min_len: int = 15,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray | None]:
    """Validates parallel OHLC(V) arrays, drops NaN/Inf/non-positive rows, and normalizes high>=low."""
    if not isinstance(closes, (list, tuple, np.ndarray)) or not isinstance(highs, (list, tuple, np.ndarray)) or not isinstance(lows, (list, tuple, np.ndarray)):
        raise ValueError(f"Se requieren al menos {min_len} velas OHLC consistentes para calcular indicadores.")
    if len(highs) != len(closes) or len(lows) != len(closes):
        raise ValueError(f"Se requieren al menos {min_len} velas OHLC consistentes para calcular indicadores.")
    has_vol = isinstance(volumes, (list, tuple, np.ndarray)) and len(volumes) == len(closes)

    c_out: list[float] = []
    h_out: list[float] = []
    l_out: list[float] = []
    v_out: list[float] = []
    for idx in range(len(closes)):
        try:
            cv = float(closes[idx])
            hv = float(highs[idx])
            lv = float(lows[idx])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(cv) and math.isfinite(hv) and math.isfinite(lv)):
            continue
        if cv <= 0.0 or hv <= 0.0 or lv <= 0.0:
            continue
        if hv < lv:
            hv, lv = lv, hv
        c_out.append(cv)
        h_out.append(hv)
        l_out.append(lv)
        if has_vol:
            vv = _safe_finite_float(volumes[idx], 0.0)
            v_out.append(max(0.0, vv))

    if len(c_out) < min_len:
        raise ValueError(
            f"Se requieren al menos {min_len} velas OHLC válidas y finitas para calcular indicadores (válidas: {len(c_out)})."
        )
    return (
        np.asarray(c_out, dtype=np.float64),
        np.asarray(h_out, dtype=np.float64),
        np.asarray(l_out, dtype=np.float64),
        np.asarray(v_out, dtype=np.float64) if has_vol else None,
    )


def _ema_series(values: np.ndarray, period: int) -> np.ndarray:
    if len(values) == 0:
        return np.asarray([], dtype=np.float64)
    alpha = 2.0 / (max(1, int(period)) + 1.0)
    out = np.empty_like(values, dtype=np.float64)
    out[0] = float(values[0])
    for i in range(1, len(values)):
        out[i] = alpha * float(values[i]) + (1.0 - alpha) * out[i - 1]
    return out


def compute_technical_indicators(
    closes: list[float],
    highs: list[float],
    lows: list[float],
    volumes: list[float] | None = None,
) -> dict[str, Any]:
    """Computes deterministic real technical indicators with NumPy (no invented prices)."""
    c, h, lo, v = _sanitize_ohlcv_series(closes, highs, lows, volumes, min_len=15)

    ema_9 = float(_ema_series(c, 9)[-1])
    ema_21 = float(_ema_series(c, 21)[-1])
    ema_50 = float(_ema_series(c, 50)[-1])
    sma_200 = float(np.mean(c[-200:])) if len(c) >= 200 else None

    # RSI-14 (Wilder smoothing approximation via EWM/mean)
    deltas = np.diff(c)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_gain = float(_ema_series(gains, 14)[-1]) if len(gains) else 0.0
    avg_loss = float(_ema_series(losses, 14)[-1]) if len(losses) else 0.0
    if avg_loss < 1e-12:
        rsi_14 = 100.0 if avg_gain > 0 else 50.0
    else:
        rs = avg_gain / avg_loss
        rsi_14 = 100.0 - (100.0 / (1.0 + rs))

    # MACD (12, 26, 9)
    ema12_arr = _ema_series(c, 12)
    ema26_arr = _ema_series(c, 26)
    macd_arr = ema12_arr - ema26_arr
    sig_arr = _ema_series(macd_arr, 9)
    macd_val = float(macd_arr[-1])
    macd_sig = float(sig_arr[-1])
    macd_hist = macd_val - macd_sig

    # Bollinger Bands (20, 2)
    bb_win = c[-20:] if len(c) >= 20 else c
    bb_mid = float(np.mean(bb_win))
    bb_std = float(np.std(bb_win))
    bb_upper = bb_mid + 2.0 * bb_std
    bb_lower = bb_mid - 2.0 * bb_std

    # ATR-14
    prev_c = np.roll(c, 1)
    prev_c[0] = c[0]
    tr = np.maximum(h - lo, np.maximum(np.abs(h - prev_c), np.abs(lo - prev_c)))
    atr_14 = float(_ema_series(tr, 14)[-1])

    lookback = min(20, len(c))
    support_recent = float(np.min(lo[-lookback:]))
    resistance_recent = float(np.max(h[-lookback:]))
    last_price = float(c[-1])

    if last_price > ema_9 > ema_21 and ema_21 > ema_50:
        trend = "alcista"
    elif last_price < ema_9 < ema_21 and ema_21 < ema_50:
        trend = "bajista"
    else:
        trend = "lateral"

    rel_volume = None
    if v is not None and len(v) == len(c):
        mean_v = float(np.mean(v[-lookback:]))
        if mean_v > 0:
            rel_volume = round(float(v[-1]) / mean_v, 2)

    return {
        "last_price": round(last_price, 4),
        "candles_analyzed": len(c),
        "trend": trend,
        "ema_9": round(ema_9, 4),
        "ema_21": round(ema_21, 4),
        "ema_50": round(ema_50, 4),
        "sma_200": round(sma_200, 4) if sma_200 is not None else None,
        "rsi_14": round(rsi_14, 2),
        "macd": round(macd_val, 4),
        "macd_signal": round(macd_sig, 4),
        "macd_hist": round(macd_hist, 4),
        "bollinger_upper": round(bb_upper, 4),
        "bollinger_mid": round(bb_mid, 4),
        "bollinger_lower": round(bb_lower, 4),
        "atr_14": round(atr_14, 4),
        "support_recent": round(support_recent, 4),
        "resistance_recent": round(resistance_recent, 4),
        "relative_volume": rel_volume,
    }


def fetch_market_analysis(symbol: str, interval: str = "1d", range_period: str = "3mo") -> dict[str, Any]:
    """Fetches real market OHLCV data via Yahoo Finance chart API (keep-alive + 20s cache) and computes technical analysis."""
    sym = normalize_ticker_symbol(symbol)
    cache_key = (sym, interval, range_period)
    now = time.monotonic()
    with _MARKET_CACHE_LOCK:
        cached = _MARKET_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _MARKET_CACHE_TTL_S:
            return dict(cached[1])

    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
    try:
        resp = _MARKET_HTTP.get(url, params={"interval": interval, "range": range_period})
        if resp.status_code != 200:
            return {"ok": False, "symbol": sym, "error": f"HTTP {resp.status_code} al consultar mercado"}

        payload = resp.json()
        res_list = ((payload.get("chart") or {}).get("result")) or []
        if not res_list:
            err = (payload.get("chart") or {}).get("error") or {}
            return {"ok": False, "symbol": sym, "error": str(err.get("description") or "Símbolo no encontrado")}

        meta = res_list[0].get("meta") or {}
        quote = ((res_list[0].get("indicators") or {}).get("quote") or [{}])[0]
        raw_c = quote.get("close") or []
        raw_h = quote.get("high") or []
        raw_l = quote.get("low") or []
        raw_v = quote.get("volume") or []

        closes: list[float] = []
        highs: list[float] = []
        lows: list[float] = []
        vols: list[float] = []
        for idx, cv in enumerate(raw_c):
            hv = raw_h[idx] if idx < len(raw_h) else None
            lv = raw_l[idx] if idx < len(raw_l) else None
            vv = raw_v[idx] if idx < len(raw_v) else 0.0
            if cv is not None and hv is not None and lv is not None:
                fcv, fhv, flv = _safe_finite_float(cv, -1.0), _safe_finite_float(hv, -1.0), _safe_finite_float(lv, -1.0)
                if fcv > 0.0 and fhv > 0.0 and flv > 0.0:
                    closes.append(fcv)
                    highs.append(max(fhv, flv))
                    lows.append(min(fhv, flv))
                    vols.append(max(0.0, _safe_finite_float(vv, 0.0)))

        if len(closes) < 15:
            return {"ok": False, "symbol": sym, "error": f"Datos históricos insuficientes para {sym} ({len(closes)} velas válidas)."}

        indicators = compute_technical_indicators(closes, highs, lows, vols)
        out = {
            "ok": True,
            "symbol": sym,
            "currency": meta.get("currency", "USD"),
            "exchange": meta.get("exchangeName", ""),
            "interval": interval,
            "range": range_period,
            "closes": closes,
            "highs": highs,
            "lows": lows,
            "indicators": indicators,
        }
        with _MARKET_CACHE_LOCK:
            _MARKET_CACHE[cache_key] = (time.monotonic(), dict(out))
        return out
    except Exception as exc:
        return {"ok": False, "symbol": sym, "error": f"Error consultando mercado: {type(exc).__name__}"}


def run_strategy_backtest(
    closes: list[float],
    *,
    initial_capital: float = 10000.0,
    fee_rate: float = 0.001,
    strategy_name: str = "ema_9_21_rsi",
) -> dict[str, Any]:
    """
    Deterministic backtester comparing EMA 9/21 crossover + RSI filter vs Buy & Hold.
    Computes exact net return %, max drawdown %, win rate %, profit factor, and trade log.
    """
    c = _sanitize_close_series(closes, min_len=30)
    cap = _safe_finite_float(initial_capital, -1.0)
    if cap <= 0.0:
        raise ValueError("El capital inicial para backtesting debe ser positivo y finito.")
    fee = max(0.0, min(0.25, _safe_finite_float(fee_rate, 0.001)))

    ema9 = _ema_series(c, 9)
    ema21 = _ema_series(c, 21)

    cash = cap
    qty = 0.0
    entry_px = 0.0
    trades: list[dict[str, Any]] = []
    equity_curve: list[float] = []

    for i in range(21, len(c)):
        px = float(c[i])
        # Compute local RSI(14) up to i
        win = c[i - 14 : i + 1]
        diffs = np.diff(win)
        g = float(np.mean(np.where(diffs > 0, diffs, 0.0)))
        lo = float(np.mean(np.where(diffs < 0, -diffs, 0.0)))
        rsi = 100.0 if lo < 1e-12 and g > 0 else (50.0 if lo < 1e-12 else 100.0 - (100.0 / (1.0 + g / lo)))

        if qty == 0.0 and ema9[i] > ema21[i] and ema9[i - 1] <= ema21[i - 1] and rsi < 72.0:
            spend = cash * (1.0 - fee)
            qty = spend / px
            entry_px = px
            cash = 0.0
        elif qty > 0.0 and (ema9[i] < ema21[i] or rsi > 78.0):
            proceeds = qty * px * (1.0 - fee)
            pnl = proceeds - (qty * entry_px)
            trades.append({
                "entry_idx": i - 1,
                "exit_idx": i,
                "entry": round(entry_px, 4),
                "exit": round(px, 4),
                "pnl": round(pnl, 2),
                "return_pct": round(((px - entry_px) / max(entry_px, 1e-12)) * 100.0, 2),
            })
            cash = proceeds
            qty = 0.0

        equity_curve.append(cash + qty * px)

    final_equity = cash + qty * float(c[-1])
    total_ret_pct = ((final_equity - cap) / cap) * 100.0
    buy_hold_pct = ((float(c[-1]) - float(c[21])) / max(float(c[21]), 1e-12)) * 100.0

    # Max drawdown calculation
    peak = equity_curve[0] if equity_curve else cap
    max_dd_pct = 0.0
    for eq in equity_curve:
        if eq > peak:
            peak = eq
        dd = ((peak - eq) / peak) * 100.0 if peak > 0 else 0.0
        if dd > max_dd_pct:
            max_dd_pct = dd

    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    win_rate = (len(wins) / len(trades) * 100.0) if trades else 0.0
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = abs(sum(t["pnl"] for t in losses))
    profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else (round(gross_win, 2) if gross_win > 0 else 0.0)

    return {
        "ok": True,
        "strategy": strategy_name,
        "candles": len(c),
        "initial_capital": round(cap, 2),
        "final_equity": round(final_equity, 2),
        "total_return_pct": round(total_ret_pct, 2),
        "buy_and_hold_pct": round(buy_hold_pct, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "trades_count": len(trades),
        "win_rate_pct": round(win_rate, 2),
        "profit_factor": profit_factor,
        "recent_trades": trades[-8:],
    }


class PaperTradingEngine:
    """Persistent Paper Trading simulator (`data/paper_trading.json`). Never uses real funds."""

    def __init__(self, state_path: Path, initial_cash: float = 10000.0) -> None:
        self.state_path = state_path
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.state: dict[str, Any] = {
            "mode": "PAPER_TRADING_SIMULATOR",
            "initial_cash": initial_cash,
            "cash_usd": initial_cash,
            "positions": {},  # symbol -> {"units": float, "avg_entry": float, "stop_loss": float|None}
            "closed_trades": [],
            "realized_pnl": 0.0,
        }
        self._load()

    def _load(self) -> None:
        if self.state_path.exists():
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self.state.update(raw)
            except Exception:
                pass

    def _save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def reset(self, initial_cash: float = 10000.0) -> dict[str, Any]:
        with self._lock:
            self.state = {
                "mode": "PAPER_TRADING_SIMULATOR",
                "initial_cash": initial_cash,
                "cash_usd": initial_cash,
                "positions": {},
                "closed_trades": [],
                "realized_pnl": 0.0,
            }
            self._save()
            return dict(self.state)

    def report(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self.state))

    def execute_paper_order(
        self,
        *,
        symbol: str,
        side: str,
        usd_amount: float,
        price: float,
        stop_loss: float | None = None,
    ) -> dict[str, Any]:
        sym = normalize_ticker_symbol(symbol)
        sd_up = (side or "").strip().upper()
        if not (math.isfinite(price) and math.isfinite(usd_amount)) or price <= 0 or usd_amount <= 0:
            raise ValueError("El monto y precio simulado deben ser positivos y finitos.")
        if stop_loss is not None and (not math.isfinite(stop_loss) or stop_loss <= 0):
            raise ValueError("El stop_loss simulado debe ser positivo y finito.")

        with self._lock:
            cash = float(self.state["cash_usd"])
            positions = self.state["positions"]
            if sd_up == "BUY":
                if usd_amount > cash:
                    raise ValueError(f"Saldo paper insuficiente (${cash:.2f} disponibles).")
                units = usd_amount / price
                cur = positions.get(sym, {"units": 0.0, "avg_entry": price, "stop_loss": stop_loss})
                tot_u = float(cur["units"]) + units
                avg_p = ((float(cur["units"]) * float(cur["avg_entry"])) + (units * price)) / tot_u
                positions[sym] = {"units": round(tot_u, 6), "avg_entry": round(avg_p, 4), "stop_loss": stop_loss}
                self.state["cash_usd"] = round(cash - usd_amount, 2)
                self._save()
                return {"ok": True, "paper_order": "BUY", "symbol": sym, "units": round(units, 6), "price": price, "cash_left": self.state["cash_usd"]}

            if sd_up == "SELL":
                cur = positions.get(sym)
                if not cur or float(cur["units"]) <= 0:
                    raise ValueError(f"No hay posición paper abierta en {sym}.")
                sell_units = min(float(cur["units"]), usd_amount / price)
                pnl = sell_units * (price - float(cur["avg_entry"]))
                self.state["cash_usd"] = round(cash + sell_units * price, 2)
                self.state["realized_pnl"] = round(float(self.state["realized_pnl"]) + pnl, 2)
                rem = float(cur["units"]) - sell_units
                if rem <= 1e-8:
                    positions.pop(sym, None)
                else:
                    cur["units"] = round(rem, 6)
                trade = {"ts": time.strftime("%Y-%m-%d %H:%M"), "symbol": sym, "units": round(sell_units, 6), "entry": cur["avg_entry"], "exit": price, "pnl": round(pnl, 2)}
                self.state["closed_trades"].append(trade)
                self._save()
                return {"ok": True, "paper_order": "SELL", "trade": trade, "cash_usd": self.state["cash_usd"]}

            raise ValueError("Lado de orden simulada debe ser BUY o SELL.")


def calculate_position_risk(
    capital: float,
    risk_percent: float,
    entry_price: float,
    stop_loss: float,
    take_profit: float = 0.0,
) -> dict[str, Any]:
    """Calculates institutional position sizing, risk exposure, R:R ratio, and safety warnings."""
    vals = (capital, risk_percent, entry_price, stop_loss)
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in vals) or capital <= 0 or risk_percent <= 0 or entry_price <= 0 or stop_loss <= 0:
        raise ValueError("Capital, porcentaje de riesgo, entrada y stop_loss deben ser positivos y finitos.")
    if not (isinstance(take_profit, (int, float)) and math.isfinite(take_profit)):
        raise ValueError("El take_profit debe ser un valor finito.")
    stop_dist = abs(entry_price - stop_loss)
    if stop_dist <= 1e-12:
        raise ValueError("El precio de entrada y el stop_loss no pueden ser iguales.")

    risk_amount = capital * (risk_percent / 100.0)
    units = risk_amount / stop_dist
    notional_value = units * entry_price
    stop_dist_pct = (stop_dist / entry_price) * 100.0
    direction = "LONG" if entry_price > stop_loss else "SHORT"

    rr_ratio: float | None = None
    breakeven_winrate_pct: float | None = None
    reward_amount: float | None = None
    if take_profit and take_profit > 0:
        tp_dist = abs(take_profit - entry_price)
        rr_ratio = round(tp_dist / stop_dist, 2)
        reward_amount = round(units * tp_dist, 2)
        if rr_ratio > 0:
            breakeven_winrate_pct = round((1.0 / (1.0 + rr_ratio)) * 100.0, 2)

    warnings: list[str] = []
    if risk_percent > 2.0:
        warnings.append(f"Riesgo por operación alto ({risk_percent}% > 2.0% recomendado).")
    if rr_ratio is not None and rr_ratio < 1.5:
        warnings.append(f"Ratio Riesgo/Beneficio desfavorable ({rr_ratio}:1 < 1.5:1 mínimo recomendado).")
    if notional_value > capital * 5.0:
        warnings.append("Exposición nocional supera 5x tu capital; verifica apalancamiento.")

    return {
        "ok": True,
        "direction": direction,
        "capital": round(capital, 2),
        "risk_percent": round(risk_percent, 2),
        "risk_amount": round(risk_amount, 2),
        "entry_price": round(entry_price, 6),
        "stop_loss": round(stop_loss, 6),
        "stop_distance_pct": round(stop_dist_pct, 2),
        "position_units": round(units, 6),
        "notional_value": round(notional_value, 2),
        "take_profit": round(take_profit, 6) if take_profit > 0 else None,
        "potential_reward": reward_amount,
        "rr_ratio": rr_ratio,
        "breakeven_winrate_pct": breakeven_winrate_pct,
        "warnings": warnings,
    }


DEFAULT_SCAN_UNIVERSE: tuple[str, ...] = (
    "BTC-USD",
    "ETH-USD",
    "SOL-USD",
    "NVDA",
    "AAPL",
    "MSFT",
    "GC=F",
    "^GSPC",
    "EURUSD=X",
)


def _compute_return_and_risk_metrics(c: np.ndarray) -> dict[str, Any]:
    ret_5d = round(((float(c[-1]) - float(c[-6])) / max(float(c[-6]), 1e-12)) * 100.0, 2) if len(c) >= 6 else None
    ret_20d = round(((float(c[-1]) - float(c[-21])) / max(float(c[-21]), 1e-12)) * 100.0, 2) if len(c) >= 21 else None
    ret_60d = round(((float(c[-1]) - float(c[-61])) / max(float(c[-61]), 1e-12)) * 100.0, 2) if len(c) >= 61 else None

    daily_rets = np.diff(c) / np.maximum(c[:-1], 1e-12)
    rf_daily = 0.04 / 252.0
    std_ret = float(np.std(daily_rets)) if len(daily_rets) else 0.0
    mean_ret = float(np.mean(daily_rets)) if len(daily_rets) else 0.0
    vol_ann_pct = round(std_ret * float(np.sqrt(252.0)) * 100.0, 2)
    sharpe = round(((mean_ret - rf_daily) / std_ret) * float(np.sqrt(252.0)), 2) if std_ret > 1e-12 else 0.0
    down_diff = np.minimum(daily_rets - rf_daily, 0.0)
    down_dev = float(np.sqrt(np.mean(down_diff**2))) if len(down_diff) else 0.0
    sortino = round(((mean_ret - rf_daily) / down_dev) * float(np.sqrt(252.0)), 2) if down_dev > 1e-12 else sharpe

    peak = float(c[0])
    asset_max_dd = 0.0
    for px in c:
        fv = float(px)
        if fv > peak:
            peak = fv
        dd = ((peak - fv) / peak) * 100.0 if peak > 0 else 0.0
        if dd > asset_max_dd:
            asset_max_dd = dd

    return {
        "ret_5d": ret_5d,
        "ret_20d": ret_20d,
        "ret_60d": ret_60d,
        "vol_ann_pct": vol_ann_pct,
        "sharpe": sharpe,
        "sortino": sortino,
        "asset_max_dd": round(asset_max_dd, 2),
    }


def _detect_market_structure(h: np.ndarray, lo: np.ndarray) -> str:
    win_n = min(20, len(h))
    mid = max(2, win_n // 2)
    h_slice, l_slice = h[-win_n:], lo[-win_n:]
    if float(np.max(h_slice[mid:])) > float(np.max(h_slice[:mid])) and float(np.min(l_slice[mid:])) >= float(np.min(l_slice[:mid])):
        return "HH_HL_ALCISTA"
    if float(np.max(h_slice[mid:])) <= float(np.max(h_slice[:mid])) and float(np.min(l_slice[mid:])) < float(np.min(l_slice[:mid])):
        return "LH_LL_BAJISTA"
    return "CONSOLIDACION"


def _detect_intraday_alignment(closes_1h: list[float] | None) -> str:
    if not closes_1h:
        return "neutral"
    clean_1h = [
        fv
        for raw in closes_1h
        if raw is not None and math.isfinite(fv := _safe_finite_float(raw, -1.0)) and fv > 0.0
    ]
    if len(clean_1h) < 21:
        return "neutral"
    c1h = np.asarray(clean_1h, dtype=np.float64)
    e9_1h = float(_ema_series(c1h, 9)[-1])
    e21_1h = float(_ema_series(c1h, 21)[-1])
    if float(c1h[-1]) > e9_1h > e21_1h:
        return "alcista"
    if float(c1h[-1]) < e9_1h < e21_1h:
        return "bajista"
    return "neutral"


def _score_quantitative_pillars(
    *,
    ind: dict[str, Any],
    bt: dict[str, Any] | None,
    market_structure: str,
    intraday_alignment: str,
    metrics: dict[str, Any],
) -> tuple[int, list[str]]:
    score = 0
    thesis: list[str] = []
    last_price = float(ind["last_price"])
    ema9, ema21, ema50, sma200 = ind["ema_9"], ind["ema_21"], ind["ema_50"], ind["sma_200"]
    rsi = float(ind["rsi_14"])
    macd_h = float(ind["macd_hist"])
    sharpe = float(metrics["sharpe"])
    sortino = float(metrics["sortino"])
    vol_ann_pct = float(metrics["vol_ann_pct"])
    ret_5d = metrics["ret_5d"]
    ret_20d = metrics["ret_20d"]

    # Pillar 1: Daily Trend (-30..+30)
    p1 = 0
    if last_price > ema9 > ema21 > ema50:
        p1 += 22
        thesis.append(f"Tendencia diaria alineada al alza (precio {last_price} > EMA9/21/50, estructura {market_structure}).")
    elif last_price < ema9 < ema21 < ema50:
        p1 -= 22
        thesis.append(f"Tendencia diaria bajista (precio {last_price} < EMA9/21/50, estructura {market_structure}).")
    elif ema9 > ema21:
        p1 += 8
    else:
        p1 -= 8
    if sma200 is not None:
        p1 += 8 if last_price > sma200 else -8
    score += max(-30, min(30, p1))

    # Pillar 2: Momentum MACD + RSI (-20..+20)
    p2 = 10 if macd_h > 0 else -10
    if 48.0 <= rsi <= 68.0:
        p2 += 10
        thesis.append(f"Impulso saludable: RSI(14) en {rsi} y MACD histograma {ind['macd_hist']}.")
    elif rsi > 78.0:
        p2 -= 8
        thesis.append(f"Alerta de sobrecompra en RSI(14)={rsi}; alto riesgo de retroceso táctico.")
    elif rsi < 32.0:
        p2 += 4 if macd_h > 0 else -6
        thesis.append(f"RSI(14) en sobreventa ({rsi}); vigilar confirmación de giro antes de sobreexponer.")
    else:
        p2 += 2 if rsi >= 50.0 else -4
    score += max(-20, min(20, p2))

    # Pillar 3: Intraday 1h + Multi-horizon returns (-15..+15)
    p3 = 7 if intraday_alignment == "alcista" else (-7 if intraday_alignment == "bajista" else 0)
    if ret_20d is not None:
        if ret_20d > 3.0 and (ret_5d is None or ret_5d > -2.0):
            p3 += 8
        elif ret_20d < -3.0:
            p3 -= 8
    score += max(-15, min(15, p3))

    # Pillar 4: Risk-adjusted Sharpe (-15..+15)
    p4 = 15 if sharpe >= 1.2 else (8 if sharpe >= 0.5 else (-15 if sharpe <= -0.5 else (-6 if sharpe < 0.0 else 0)))
    score += p4
    thesis.append(f"Métrica riesgo-retorno: Sharpe {sharpe}, Sortino {sortino}, volatilidad anual {vol_ann_pct}%.")

    # Pillar 5: Historical Backtest expectancy (-10..+10)
    p5 = 0
    if bt and bt.get("ok"):
        pf = float(bt.get("profit_factor") or 0.0)
        tot_ret = float(bt.get("total_return_pct") or 0.0)
        if tot_ret > 0 and pf >= 1.2:
            p5 = 10
            thesis.append(f"Backtest favorable EMA9/21+RSI: +{tot_ret}% (Profit Factor {pf}, WinRate {bt.get('win_rate_pct')}%).")
        elif tot_ret < -5.0 or (bt.get("trades_count", 0) > 2 and pf < 0.85):
            p5 = -8
            thesis.append(f"Backtest histórico débil ({tot_ret}%, PF {pf}); exige prudencia táctica.")
    score += p5

    # Pillar 6: Relative volume confirmation (-10..+10)
    rel_vol = ind.get("relative_volume")
    p6 = 0
    if rel_vol is not None:
        if float(rel_vol) >= 1.15:
            p6 = 10 if score >= 0 else -10
            thesis.append(f"Confirmación institucional de volumen relativo ({rel_vol}x sobre media).")
        elif float(rel_vol) < 0.7:
            p6 = -3 if score > 0 else 0
    return max(-100, min(100, int(score + p6))), thesis


def _build_operational_levels(score: int, last_price: float, atr: float, sup: float) -> tuple[str, float, float, float]:
    if score >= 45:
        verdict = "COMPRAR FUERTE (STRONG BUY)"
    elif score >= 20:
        verdict = "COMPRAR / ACUMULAR (BUY)"
    elif score > -20:
        verdict = "MANTENER / ESPERAR MEJOR ENTRADA (HOLD)"
    elif score > -45:
        verdict = "VENDER / TOMAR GANANCIAS (SELL)"
    else:
        verdict = "EVITAR / SESGO BAJISTA FUERTE (STRONG SELL)"

    if score >= 0:
        candidate_sl = min(sup, last_price - 1.5 * atr) if sup > last_price * 0.88 else (last_price - 1.8 * atr)
        stop_loss = round(max(0.0001, candidate_sl), 4)
        if abs(last_price - stop_loss) <= 1e-6:
            stop_loss = round(max(0.0001, last_price * 0.99), 4)
        risk_unit = max(last_price - stop_loss, last_price * 0.01)
        tp1 = round(last_price + 2.0 * risk_unit, 4)
        tp2 = round(last_price + 3.2 * risk_unit, 4)
    else:
        stop_loss = round(last_price + 1.8 * atr, 4)
        risk_unit = max(stop_loss - last_price, last_price * 0.01)
        tp1 = round(max(0.0001, last_price - 2.0 * risk_unit), 4)
        tp2 = round(max(0.0001, last_price - 3.2 * risk_unit), 4)
    return verdict, stop_loss, tp1, tp2


def compute_quantitative_decision(
    symbol: str,
    closes_1d: list[float],
    highs_1d: list[float],
    lows_1d: list[float],
    volumes_1d: list[float] | None = None,
    *,
    closes_1h: list[float] | None = None,
    capital_usd: float = 10000.0,
    risk_percent: float = 1.5,
) -> dict[str, Any]:
    """
    Deterministic multi-factor quantitative investment decision engine:
    Combines daily/intraday trend structure, momentum, risk-adjusted Sharpe/Sortino,
    backtest expectancy, relative volume, and ATR-based SL/TP + position sizing.
    """
    sym = normalize_ticker_symbol(symbol)
    c, h, lo, v = _sanitize_ohlcv_series(closes_1d, highs_1d, lows_1d, volumes_1d, min_len=15)
    cap_safe = _safe_finite_float(capital_usd, 10000.0)
    if cap_safe <= 0.0:
        cap_safe = 10000.0
    risk_safe = max(0.1, min(25.0, _safe_finite_float(risk_percent, 1.5)))

    ind = compute_technical_indicators(c.tolist(), h.tolist(), lo.tolist(), v.tolist() if v is not None else None)
    bt = run_strategy_backtest(c.tolist(), initial_capital=cap_safe) if len(c) >= 30 else None

    metrics = _compute_return_and_risk_metrics(c)
    market_structure = _detect_market_structure(h, lo)
    intraday_alignment = _detect_intraday_alignment(closes_1h)
    score, thesis = _score_quantitative_pillars(
        ind=ind,
        bt=bt,
        market_structure=market_structure,
        intraday_alignment=intraday_alignment,
        metrics=metrics,
    )

    last_price = float(ind["last_price"])
    atr = max(float(ind["atr_14"]), last_price * 0.005)
    sup = float(ind["support_recent"])
    verdict, stop_loss, tp1, tp2 = _build_operational_levels(score, last_price, atr, sup)

    position_plan = calculate_position_risk(
        capital=cap_safe,
        risk_percent=risk_safe,
        entry_price=last_price,
        stop_loss=stop_loss,
        take_profit=tp1,
    )
    recommended_capital_usd = round(min(float(position_plan["notional_value"]), cap_safe * 0.25), 2)
    confidence_pct = min(95, max(35, 50 + int(abs(score) * 0.45)))

    return {
        "ok": True,
        "symbol": sym,
        "verdict": verdict,
        "conviction_score": score,
        "confidence_pct": confidence_pct,
        "entry_price": round(last_price, 4),
        "stop_loss": stop_loss,
        "take_profit_1": tp1,
        "take_profit_2": tp2,
        "recommended_capital_usd": recommended_capital_usd,
        "market_structure": market_structure,
        "intraday_alignment": intraday_alignment,
        "returns": {
            "ret_5d_pct": metrics["ret_5d"],
            "ret_20d_pct": metrics["ret_20d"],
            "ret_60d_pct": metrics["ret_60d"],
        },
        "risk_metrics": {
            "volatility_annual_pct": metrics["vol_ann_pct"],
            "sharpe_ratio": metrics["sharpe"],
            "sortino_ratio": metrics["sortino"],
            "asset_max_drawdown_pct": metrics["asset_max_dd"],
        },
        "indicators": ind,
        "backtest_summary": bt,
        "position_plan": position_plan,
        "thesis": thesis[:6],
    }


def _classify_market_regime(evaluated: list[dict[str, Any]]) -> str:
    risk_assets = [e for e in evaluated if e["symbol"] != "GC=F"]
    avg_risk_score = sum(e["conviction_score"] for e in risk_assets) / len(risk_assets) if risk_assets else 0.0
    gold_item = next((e for e in evaluated if e["symbol"] == "GC=F"), None)
    if avg_risk_score >= 18.0:
        return "RISK-ON ALCISTA"
    if gold_item and avg_risk_score < 0.0 and gold_item["conviction_score"] > avg_risk_score:
        return "DEFENSIVO / REFUGIO"
    return "SELECTIVO / ROTACIÓN"


def _build_portfolio_allocation(evaluated: list[dict[str, Any]], capital_usd: float) -> list[dict[str, Any]]:
    candidates = [e for e in evaluated if int(e["conviction_score"]) >= 15][:4]
    allocation: list[dict[str, Any]] = []
    allocated_pct = 0.0
    if candidates:
        total_w = sum(max(1, int(c_item["conviction_score"])) for c_item in candidates)
        for c_item in candidates:
            raw_pct = (max(1, int(c_item["conviction_score"])) / total_w) * 80.0
            pct = round(min(25.0, raw_pct), 2)
            allocated_pct += pct
            allocation.append({
                "symbol": c_item["symbol"],
                "allocation_pct": pct,
                "amount_usd": round(capital_usd * (pct / 100.0), 2),
                "verdict": c_item["verdict"],
                "conviction_score": c_item["conviction_score"],
                "entry_price": c_item["entry_price"],
                "stop_loss": c_item["stop_loss"],
                "take_profit_1": c_item["take_profit_1"],
            })

    cash_pct = round(max(20.0, 100.0 - allocated_pct), 2)
    allocation.append({
        "symbol": "LIQUIDEZ_USD (Reserva táctica)",
        "allocation_pct": cash_pct,
        "amount_usd": round(capital_usd * (cash_pct / 100.0), 2),
        "verdict": "RESERVA TÁCTICA",
        "conviction_score": 0,
    })
    return allocation


def scan_market_opportunities(
    symbols: list[str] | None = None,
    *,
    capital_usd: float = 10000.0,
    risk_percent: float = 1.5,
) -> dict[str, Any]:
    """Scans multiple assets concurrently and constructs an optimal risk-capped portfolio allocation."""
    raw_list = list(DEFAULT_SCAN_UNIVERSE) if symbols is None else list(symbols)
    universe = list(dict.fromkeys(normalize_ticker_symbol(str(s)) for s in raw_list if str(s).strip()))
    if not universe:
        return {"ok": False, "error": "Lista de símbolos vacía para escaneo de mercado."}

    cap_safe = max(100.0, _safe_finite_float(capital_usd, 10000.0))
    risk_safe = max(0.1, min(25.0, _safe_finite_float(risk_percent, 1.5)))

    def _eval_one(sym: str) -> dict[str, Any] | None:
        try:
            d1 = fetch_market_analysis(sym, interval="1d", range_period="6mo")
            if not d1.get("ok"):
                return None
            d1h = fetch_market_analysis(sym, interval="1h", range_period="1mo")
            c1h = d1h.get("closes") if d1h.get("ok") else None
            return compute_quantitative_decision(
                sym,
                d1["closes"],
                d1["highs"],
                d1["lows"],
                None,
                closes_1h=c1h,
                capital_usd=cap_safe,
                risk_percent=risk_safe,
            )
        except Exception:
            return None

    evaluated: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(universe))) as pool:
        for res in pool.map(_eval_one, universe):
            if res and res.get("ok"):
                evaluated.append(res)

    if not evaluated:
        return {"ok": False, "error": "No se pudieron obtener cotizaciones reales de mercado."}

    evaluated.sort(key=lambda x: int(x["conviction_score"]), reverse=True)
    market_regime = _classify_market_regime(evaluated)
    allocation = _build_portfolio_allocation(evaluated, cap_safe)
    ranking = [
        {
            "symbol": e["symbol"],
            "verdict": e["verdict"],
            "conviction_score": e["conviction_score"],
            "confidence_pct": e["confidence_pct"],
            "entry_price": e["entry_price"],
            "stop_loss": e["stop_loss"],
            "take_profit_1": e["take_profit_1"],
            "sharpe_ratio": e["risk_metrics"]["sharpe_ratio"],
        }
        for e in evaluated
    ]

    return {
        "ok": True,
        "scanned_count": len(evaluated),
        "capital_usd": round(cap_safe, 2),
        "market_regime": market_regime,
        "top_pick": ranking[0],
        "ranking": ranking,
        "portfolio_allocation": allocation,
    }


def analyze_financial_scenario(args: dict[str, Any]) -> dict[str, Any]:
    """
    Deterministic NPV / IRR / Debt-vs-Investment / Emergency-Buffer financial decision analyzer.
    """
    initial_capital = max(0.0, _safe_finite_float(args.get("initial_capital", 5000.0), 5000.0))
    monthly_cashflow = _safe_finite_float(args.get("monthly_cashflow", 0.0), 0.0)
    try:
        horizon_months = max(1, min(360, int(args.get("horizon_months", 24))))
    except (TypeError, ValueError):
        horizon_months = 24
    discount_annual_pct = max(0.0, min(500.0, _safe_finite_float(args.get("discount_rate_annual_pct", 10.0), 10.0)))
    debt_amount = max(0.0, _safe_finite_float(args.get("debt_amount", 0.0), 0.0))
    debt_apr_pct = max(0.0, min(500.0, _safe_finite_float(args.get("debt_apr_pct", 0.0), 0.0)))
    expected_return_annual_pct = max(-95.0, min(500.0, _safe_finite_float(args.get("expected_investment_return_annual_pct", 12.0), 12.0)))
    monthly_expenses = max(1.0, _safe_finite_float(args.get("monthly_expenses", 1000.0), 1000.0))
    current_emergency_fund = max(0.0, _safe_finite_float(args.get("current_emergency_fund", 3000.0), 3000.0))

    emergency_months = round(current_emergency_fund / monthly_expenses, 2)
    r_m = (1.0 + discount_annual_pct / 100.0) ** (1.0 / 12.0) - 1.0

    npv_usd: float | None = None
    irr_annual_pct: float | None = None
    roi_total_pct: float | None = None
    payback_months: float | None = None

    if monthly_cashflow > 0 and initial_capital > 0:
        disc_flows = sum(monthly_cashflow / ((1.0 + r_m) ** t) for t in range(1, horizon_months + 1))
        npv_usd = round(-initial_capital + disc_flows, 2)
        total_in = monthly_cashflow * horizon_months
        roi_total_pct = round(((total_in - initial_capital) / initial_capital) * 100.0, 2)
        payback_months = round(initial_capital / monthly_cashflow, 1)

        def _npv_at(rm: float) -> float:
            if rm <= -0.99:
                return 1e12
            return -initial_capital + sum(monthly_cashflow / ((1.0 + rm) ** t) for t in range(1, horizon_months + 1))

        lo_r, hi_r = -0.45, 0.80
        f_lo, f_hi = _npv_at(lo_r), _npv_at(hi_r)
        if f_lo * f_hi <= 0:
            for _ in range(50):
                mid_r = (lo_r + hi_r) / 2.0
                if _npv_at(mid_r) > 0:
                    lo_r = mid_r
                else:
                    hi_r = mid_r
            rm_est = (lo_r + hi_r) / 2.0
            irr_annual_pct = round((((1.0 + rm_est) ** 12) - 1.0) * 100.0, 2)

    years = horizon_months / 12.0
    compounded_value = round(initial_capital * ((1.0 + expected_return_annual_pct / 100.0) ** years), 2)
    projected_gain = round(compounded_value - initial_capital, 2)
    payoff_amt = min(initial_capital, debt_amount)
    debt_interest_saved = round(payoff_amt * ((1.0 + debt_apr_pct / 100.0) ** years - 1.0), 2)

    reasons: list[str] = []
    if emergency_months < 3.0 and initial_capital > 0:
        decision = "COMPLETAR FONDO DE EMERGENCIA (3 MESES) Y LUEGO INVERTIR"
        needed = round(max(0.0, 3.0 * monthly_expenses - current_emergency_fund), 2)
        reasons.append(f"Tu colchón actual cubre {emergency_months} meses de gastos (< 3 meses mínimos). Reserva primero ${needed} USD líquidos.")
    elif debt_amount > 0 and debt_apr_pct > max(discount_annual_pct, expected_return_annual_pct):
        decision = "PRIORIZAR PAGO DE DEUDA CARA"
        reasons.append(
            f"La deuda al {debt_apr_pct}% APR cuesta más que el rendimiento esperado ({expected_return_annual_pct}%): "
            f"amortizar ${payoff_amt} USD ahorra ~${debt_interest_saved} USD garantizados en {horizon_months} meses."
        )
    elif monthly_cashflow > 0 and npv_usd is not None:
        if npv_usd > 0 and (irr_annual_pct is None or irr_annual_pct > discount_annual_pct):
            decision = "APROBAR PROYECTO / INVERSIÓN (VAN POSITIVO Y TIR SUPERIOR AL COSTE DE CAPITAL)"
            reasons.append(f"VAN=${npv_usd} USD, TIR anualizada≈{irr_annual_pct}%, ROI={roi_total_pct}% y recuperación en {payback_months} meses.")
        else:
            decision = "RECHAZAR PROYECTO E INVERTIR EN PORTAFOLIO DIVERSIFICADO"
            reasons.append(f"VAN negativo (${npv_usd} USD) frente a tasa mínima del {discount_annual_pct}% anual; conviene alternativa diversificada.")
    else:
        decision = "INVERTIR GRADUALMENTE EN PORTAFOLIO DIVERSIFICADO"
        reasons.append(
            f"Colchón de emergencia saludable ({emergency_months} meses). ${initial_capital} USD al {expected_return_annual_pct}% anual "
            f"proyectan ${compounded_value} USD (+${projected_gain} USD) en {horizon_months} meses."
        )

    return {
        "ok": True,
        "decision": decision,
        "emergency_months_covered": emergency_months,
        "initial_capital": round(initial_capital, 2),
        "horizon_months": horizon_months,
        "npv_usd": npv_usd,
        "irr_annual_pct": irr_annual_pct,
        "roi_total_pct": roi_total_pct,
        "payback_months": payback_months,
        "compounded_investment_value": compounded_value,
        "debt_interest_saved": debt_interest_saved,
        "reasons": reasons,
    }


def _simulate_gbm_paths(
    closes: np.ndarray,
    entry_price: float,
    *,
    horizon_days: int,
    simulations: int,
    seed: int,
) -> tuple[np.ndarray, int, int]:
    log_rets = np.diff(np.log(np.maximum(closes, 1e-12)))
    mu = float(np.mean(log_rets)) if len(log_rets) else 0.0
    sigma = max(1e-4, float(np.std(log_rets))) if len(log_rets) else 0.015
    drift = mu - 0.5 * (sigma**2)
    h_days = max(5, min(365, int(horizon_days)))
    n_sims = max(200, min(5000, int(simulations)))
    rng = np.random.default_rng(seed)
    shocks = rng.normal(drift, sigma, size=(n_sims, h_days))
    paths = entry_price * np.exp(np.cumsum(shocks, axis=1))
    return paths, h_days, n_sims


def _evaluate_scenario_outcomes(
    paths: np.ndarray,
    *,
    entry_price: float,
    sl: float,
    tp1: float,
    score: int,
    h_days: int,
) -> dict[str, Any]:
    finals = paths[:, -1]
    prob_profit_pct = round(float(np.mean(finals > entry_price)) * 100.0, 1)
    if score >= 0:
        hit_tp, hit_sl = paths >= tp1, paths <= sl
    else:
        hit_tp, hit_sl = paths <= tp1, paths >= sl
    tp_day = np.where(np.any(hit_tp, axis=1), np.argmax(hit_tp, axis=1), h_days + 1)
    sl_day = np.where(np.any(hit_sl, axis=1), np.argmax(hit_sl, axis=1), h_days + 1)
    prob_hit_tp_before_sl_pct = round(float(np.mean(tp_day < sl_day)) * 100.0, 1)
    expected_value_pct = round(float(np.mean((finals - entry_price) / max(entry_price, 1e-12)) * 100.0), 2)

    if score >= 25 and prob_hit_tp_before_sl_pct >= 45.0 and expected_value_pct >= 1.5:
        own_decision = "EJECUTAR ENTRADA LONG AUTÓNOMA"
    elif score >= 10 and expected_value_pct > 0.0:
        own_decision = "ACUMULAR EN RETROCESO A SOPORTE"
    elif score <= -20:
        own_decision = "REDUCIR EXPOSICIÓN / SALIR"
    else:
        own_decision = "MANTENER LIQUIDEZ / ESPERAR RUPTURA"

    return {
        "bull_px": float(np.percentile(finals, 80)),
        "base_px": float(np.percentile(finals, 50)),
        "p35_px": float(np.percentile(finals, 35)),
        "p65_px": float(np.percentile(finals, 65)),
        "bear_px": float(np.percentile(finals, 20)),
        "var95_px": float(np.percentile(finals, 5)),
        "prob_profit_pct": prob_profit_pct,
        "prob_hit_tp_before_sl_pct": prob_hit_tp_before_sl_pct,
        "expected_value_pct": expected_value_pct,
        "own_decision": own_decision,
    }


def run_predictive_scenarios(
    symbol: str,
    closes_1d: list[float],
    highs_1d: list[float],
    lows_1d: list[float],
    volumes_1d: list[float] | None = None,
    *,
    closes_1h: list[float] | None = None,
    horizon_days: int = 30,
    simulations: int = 1500,
    capital_usd: float = 10000.0,
    risk_percent: float = 1.5,
    seed: int = 42,
) -> dict[str, Any]:
    """
    Predictive scenario engine ('¿Qué podría pasar?') using multi-factor evaluation + vectorized Monte Carlo GBM.
    Produces Bull (P80), Base (P50), and Bear (P20 / VaR95) paths, TP-before-SL probability,
    autonomous if-then contingency plan, and JARVIS's own actionable decision.
    """
    c, h, lo, v = _sanitize_ohlcv_series(closes_1d, highs_1d, lows_1d, volumes_1d, min_len=15)
    base = compute_quantitative_decision(
        symbol,
        c.tolist(),
        h.tolist(),
        lo.tolist(),
        v.tolist() if v is not None else None,
        closes_1h=closes_1h,
        capital_usd=capital_usd,
        risk_percent=risk_percent,
    )
    sym = base["symbol"]
    ind = base["indicators"]
    entry_price = float(base["entry_price"])
    sl = float(base["stop_loss"])
    tp1 = float(base["take_profit_1"])
    sup = float(ind["support_recent"])
    res = float(ind["resistance_recent"])
    score = int(base["conviction_score"])

    paths, h_days, n_sims = _simulate_gbm_paths(
        c,
        entry_price,
        horizon_days=horizon_days,
        simulations=simulations,
        seed=seed,
    )
    stats = _evaluate_scenario_outcomes(
        paths,
        entry_price=entry_price,
        sl=sl,
        tp1=tp1,
        score=score,
        h_days=h_days,
    )

    def _ret_pct(target: float) -> float:
        return round(((target - entry_price) / max(entry_price, 1e-12)) * 100.0, 2)

    bull_px, base_px, bear_px, var95_px = stats["bull_px"], stats["base_px"], stats["bear_px"], stats["var95_px"]
    if_then_plan = {
        "if_bull_breakout": f"Si consolida sobre resistencia {res}, proyecta escenario alcista hacia {round(bull_px, 4)} tomando parciales en {tp1} y {base['take_profit_2']}.",
        "if_pullback": f"Si retrocede hacia soporte {sup} sin perder {sl}, es zona óptima de recompra escalonada para mejorar ratio R:R.",
        "if_invalidation": f"Si perfora con cierre de vela el Stop Loss en {sl}, invalidar tesis alcista inmediatamente para evitar caída hacia {round(var95_px, 4)}.",
    }

    return {
        "ok": True,
        "symbol": sym,
        "horizon_days": h_days,
        "simulations": n_sims,
        "own_decision": stats["own_decision"],
        "verdict": base["verdict"],
        "conviction_score": score,
        "entry_price": entry_price,
        "stop_loss": sl,
        "take_profit_1": tp1,
        "take_profit_2": base["take_profit_2"],
        "recommended_capital_usd": base["recommended_capital_usd"],
        "prob_profit_pct": stats["prob_profit_pct"],
        "prob_hit_tp_before_sl_pct": stats["prob_hit_tp_before_sl_pct"],
        "expected_value_pct": stats["expected_value_pct"],
        "bull_case": {
            "percentile": "P80",
            "target_price": round(bull_px, 4),
            "return_pct": _ret_pct(bull_px),
            "probability_pct": 20.0,
            "catalyst": f"Ruptura sostenida de resistencia ({res}) con volumen relativo.",
        },
        "base_case": {
            "percentile": "P50",
            "target_price": round(base_px, 4),
            "return_pct": _ret_pct(base_px),
            "band_p35_p65": [round(stats["p35_px"], 4), round(stats["p65_px"], 4)],
        },
        "bear_case": {
            "percentile": "P20 / VaR95",
            "target_price": round(bear_px, 4),
            "return_pct": _ret_pct(bear_px),
            "var95_price": round(var95_px, 4),
            "invalidation_sl": sl,
        },
        "if_then_plan": if_then_plan,
        "thesis": base["thesis"],
    }


def _resolve_tool_ohlcv_inputs(
    sym: str,
    args: dict[str, Any],
) -> tuple[list[float], list[float], list[float], list[float] | None, list[float] | None] | dict[str, Any]:
    closes_ov = args.get("closes_1d")
    highs_ov = args.get("highs_1d")
    lows_ov = args.get("lows_1d")
    if closes_ov:
        c1d = [float(x) for x in closes_ov]
        h1d = [float(x) for x in highs_ov] if highs_ov else [x * 1.01 for x in c1d]
        l1d = [float(x) for x in lows_ov] if lows_ov else [x * 0.99 for x in c1d]
        c1h = [float(x) for x in args["closes_1h"]] if args.get("closes_1h") else None
        vols = [float(x) for x in args["volumes_1d"]] if args.get("volumes_1d") else None
        return c1d, h1d, l1d, vols, c1h
    d1 = fetch_market_analysis(sym, interval="1d", range_period="6mo")
    if not d1.get("ok"):
        return d1
    d1h = fetch_market_analysis(sym, interval="1h", range_period="1mo")
    c1h = d1h.get("closes") if d1h.get("ok") else None
    return d1["closes"], d1["highs"], d1["lows"], None, c1h


def register_trading_tools(registry: InMemoryToolRegistry, *, paper_engine: PaperTradingEngine | None = None) -> None:
    def analyze_market_handler(args: dict[str, Any]) -> dict[str, Any]:
        out = fetch_market_analysis(
            str(args.get("symbol") or "BTC-USD"),
            interval=str(args.get("interval") or "1d"),
            range_period=str(args.get("range_period") or "3mo"),
        )
        # Keep return concise for callers while preserving indicators
        if out.get("ok") and "closes" in out and len(out["closes"]) > 15:
            out["recent_closes_count"] = len(out["closes"])
            out.pop("closes", None)
            out.pop("highs", None)
            out.pop("lows", None)
        return out

    def verify_market(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        ind = (out or {}).get("indicators") or {}
        return VerificationResult(
            verified=ok,
            strategy="real_market_ohlcv_indicators",
            evidence={
                "symbol": (out or {}).get("symbol"),
                "last_price": ind.get("last_price"),
                "trend": ind.get("trend"),
                "rsi_14": ind.get("rsi_14"),
            },
            message="Análisis técnico real verificado." if ok else str((out or {}).get("error") or "Error de mercado"),
        )

    def risk_handler(args: dict[str, Any]) -> dict[str, Any]:
        return calculate_position_risk(
            capital=float(args.get("capital") or 0),
            risk_percent=float(args.get("risk_percent") or 1.0),
            entry_price=float(args.get("entry_price") or 0),
            stop_loss=float(args.get("stop_loss") or 0),
            take_profit=float(args.get("take_profit") or 0.0),
        )

    def verify_risk(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="deterministic_risk_math",
            evidence={
                "risk_amount": (out or {}).get("risk_amount"),
                "position_units": (out or {}).get("position_units"),
                "rr_ratio": (out or {}).get("rr_ratio"),
            },
        )

    def backtest_handler(args: dict[str, Any]) -> dict[str, Any]:
        closes = args.get("closes")
        sym = str(args.get("symbol") or "BTC-USD")
        if not closes:
            mkt = fetch_market_analysis(sym, interval=str(args.get("interval") or "1d"), range_period=str(args.get("range_period") or "6mo"))
            if not mkt.get("ok"):
                return mkt
            closes = mkt["closes"]
        bt = run_strategy_backtest(
            [float(x) for x in closes],
            initial_capital=float(args.get("initial_capital") or 10000.0),
        )
        bt["symbol"] = normalize_ticker_symbol(sym)
        return bt

    def verify_backtest(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="deterministic_backtest",
            evidence={
                "symbol": (out or {}).get("symbol"),
                "total_return_pct": (out or {}).get("total_return_pct"),
                "max_drawdown_pct": (out or {}).get("max_drawdown_pct"),
                "trades": (out or {}).get("trades_count"),
            },
        )

    def paper_trade_handler(args: dict[str, Any]) -> dict[str, Any]:
        if paper_engine is None:
            raise RuntimeError("Motor de Paper Trading no inicializado.")
        action = str(args.get("action") or "report").strip().lower()
        if action == "report":
            return paper_engine.report()
        if action == "reset":
            return paper_engine.reset(float(args.get("initial_cash") or 10000.0))
        sym = str(args.get("symbol") or "BTC-USD")
        px = float(args.get("price") or 0.0)
        if px <= 0:
            mkt = fetch_market_analysis(sym, interval="1d", range_period="1mo")
            if not mkt.get("ok"):
                return {"ok": False, "error": "No se pudo obtener precio real de mercado para orden simulada."}
            px = float(mkt["indicators"]["last_price"])
        return paper_engine.execute_paper_order(
            symbol=sym,
            side=action,
            usd_amount=float(args.get("usd_amount") or 500.0),
            price=px,
            stop_loss=float(args["stop_loss"]) if args.get("stop_loss") else None,
        )

    def verify_paper(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and ("cash_usd" in out or bool(out.get("ok")))
        return VerificationResult(verified=ok, strategy="paper_portfolio_state", evidence={"keys": list((out or {}).keys())[:6]})

    def real_trade_handler(args: dict[str, Any]) -> dict[str, Any]:
        # R2 explicit financial limit guard; reports missing broker connector honestly without simulating real money!
        cap = float(args.get("capital_usd") or 0)
        stop = float(args.get("stop_loss") or 0)
        if cap <= 0 or stop <= 0:
            raise ValueError("Operaciones con dinero real exigen límite de capital positivo y stop_loss obligatorio.")
        return {
            "ok": False,
            "reason": "Causa técnica: no hay conector de broker con dinero real autenticado; usa `paper_trade_simulator` mientras configuras credenciales API.",
        }

    def decision_handler(args: dict[str, Any]) -> dict[str, Any]:
        sym = str(args.get("symbol") or "BTC-USD")
        default_cap = float(paper_engine.report().get("cash_usd", 10000.0)) if paper_engine else 10000.0
        capital_usd = _safe_finite_float(args.get("capital_usd") or default_cap or 10000.0, 10000.0)
        risk_pct = _safe_finite_float(args.get("risk_percent") or 1.5, 1.5)
        resolved = _resolve_tool_ohlcv_inputs(sym, args)
        if isinstance(resolved, dict):
            return resolved
        c1d, h1d, l1d, vols, c1h = resolved

        dec = compute_quantitative_decision(
            sym,
            c1d,
            h1d,
            l1d,
            vols,
            closes_1h=c1h,
            capital_usd=capital_usd,
            risk_percent=risk_pct,
        )
        if bool(args.get("auto_execute_paper")) and paper_engine is not None and dec.get("ok"):
            rep = paper_engine.report()
            sc_val = int(dec["conviction_score"])
            norm_sym = dec["symbol"]
            px = float(dec["entry_price"])
            if sc_val >= 20:
                amt = min(float(dec["recommended_capital_usd"]), float(rep.get("cash_usd", 0.0)) * 0.25)
                if amt >= 10.0:
                    dec["paper_execution"] = paper_engine.execute_paper_order(
                        symbol=norm_sym,
                        side="BUY",
                        usd_amount=round(amt, 2),
                        price=px,
                        stop_loss=float(dec["stop_loss"]),
                    )
            elif sc_val <= -20 and norm_sym in (rep.get("positions") or {}):
                units = float(rep["positions"][norm_sym]["units"])
                dec["paper_execution"] = paper_engine.execute_paper_order(
                    symbol=norm_sym,
                    side="SELL",
                    usd_amount=round(units * px, 2),
                    price=px,
                )
        return dec

    def verify_decision(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and "verdict" in out
        return VerificationResult(
            verified=ok,
            strategy="quantitative_investment_decision",
            evidence={
                "symbol": (out or {}).get("symbol"),
                "verdict": (out or {}).get("verdict"),
                "score": (out or {}).get("conviction_score"),
            },
        )

    def scanner_handler(args: dict[str, Any]) -> dict[str, Any]:
        default_cap = float(paper_engine.report().get("cash_usd", 10000.0)) if paper_engine else 10000.0
        return scan_market_opportunities(
            args.get("symbols"),
            capital_usd=float(args.get("capital_usd") or default_cap or 10000.0),
            risk_percent=float(args.get("risk_percent") or 1.5),
        )

    def verify_scanner(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and len(out.get("portfolio_allocation") or []) > 0
        return VerificationResult(
            verified=ok,
            strategy="multi_asset_portfolio_ranking",
            evidence={"scanned": (out or {}).get("scanned_count", 0), "regime": (out or {}).get("market_regime")},
        )

    def financial_scenario_handler(args: dict[str, Any]) -> dict[str, Any]:
        return analyze_financial_scenario(args)

    def verify_financial(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and bool(out.get("decision"))
        return VerificationResult(
            verified=ok,
            strategy="financial_npv_irr_decision",
            evidence={"decision": (out or {}).get("decision"), "npv_usd": (out or {}).get("npv_usd")},
        )

    def predict_handler(args: dict[str, Any]) -> dict[str, Any]:
        sym = str(args.get("symbol") or "BTC-USD")
        horizon_days = int(args.get("horizon_days") or 30)
        default_cap = float(paper_engine.report().get("cash_usd", 10000.0)) if paper_engine else 10000.0
        capital_usd = _safe_finite_float(args.get("capital_usd") or default_cap or 10000.0, 10000.0)
        risk_pct = _safe_finite_float(args.get("risk_percent") or 1.5, 1.5)
        resolved = _resolve_tool_ohlcv_inputs(sym, args)
        if isinstance(resolved, dict):
            return resolved
        c1d, h1d, l1d, _vols, c1h = resolved

        pred = run_predictive_scenarios(
            sym,
            c1d,
            h1d,
            l1d,
            closes_1h=c1h,
            horizon_days=horizon_days,
            capital_usd=capital_usd,
            risk_percent=risk_pct,
        )
        if bool(args.get("auto_execute_paper")) and paper_engine is not None and pred.get("own_decision") == "EJECUTAR ENTRADA LONG AUTÓNOMA":
            rep = paper_engine.report()
            amt = min(float(pred["recommended_capital_usd"]), float(rep.get("cash_usd", 0.0)) * 0.25)
            if amt >= 10.0:
                pred["paper_execution"] = paper_engine.execute_paper_order(
                    symbol=pred["symbol"],
                    side="BUY",
                    usd_amount=round(amt, 2),
                    price=float(pred["entry_price"]),
                    stop_loss=float(pred["stop_loss"]),
                )
        return pred

    def verify_predict(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and "own_decision" in out
        return VerificationResult(
            verified=ok,
            strategy="monte_carlo_scenario_prediction",
            evidence={
                "symbol": (out or {}).get("symbol"),
                "own_decision": (out or {}).get("own_decision"),
                "prob_profit_pct": (out or {}).get("prob_profit_pct"),
            },
        )

    registry.register(
        ToolSpec(
            name="analyze_market_ticker",
            description="Obtiene precios OHLCV reales e indicadores técnicos (EMA 9/21/50, SMA200, RSI, MACD, Bollinger, ATR, soportes/resistencias).",
            risk_level=RiskLevel.R0,
            verification_strategy="real_market_ohlcv_indicators",
            parameters_schema={"symbol": "string", "interval": "string", "range_period": "string"},
        ),
        analyze_market_handler,
        verify_market,
    )
    registry.register(
        ToolSpec(
            name="calculate_trading_risk",
            description="Calcula tamaño exacto de posición, riesgo monetario, ratio R:R y tasa de acierto de equilibrio.",
            risk_level=RiskLevel.R0,
            verification_strategy="deterministic_risk_math",
            parameters_schema={
                "capital": "number",
                "risk_percent": "number",
                "entry_price": "number",
                "stop_loss": "number",
                "take_profit": "number",
            },
        ),
        risk_handler,
        verify_risk,
    )
    registry.register(
        ToolSpec(
            name="backtest_strategy",
            description="Ejecuta backtesting histórico de estrategia EMA 9/21 + RSI y genera informe de retorno, win-rate y drawdown.",
            risk_level=RiskLevel.R0,
            verification_strategy="deterministic_backtest",
            parameters_schema={"symbol": "string", "interval": "string", "initial_capital": "number"},
        ),
        backtest_handler,
        verify_backtest,
    )
    registry.register(
        ToolSpec(
            name="paper_trade_simulator",
            description="Simulador de Paper Trading persistente (comprar, vender, consultar cartera o reiniciar saldo virtual).",
            risk_level=RiskLevel.R1,
            side_effects=["paper_portfolio_update"],
            reversible=True,
            verification_strategy="paper_portfolio_state",
            parameters_schema={"action": "string", "symbol": "string", "usd_amount": "number", "stop_loss": "number"},
        ),
        paper_trade_handler,
        verify_paper,
    )
    registry.register(
        ToolSpec(
            name="place_real_trade_order",
            description="Orden con dinero real (R2: exige confirmación explícita, límite de capital y stop_loss; nunca inventa ejecución).",
            risk_level=RiskLevel.R2,
            side_effects=["financial_real_order"],
            verification_strategy="none",
            parameters_schema={"symbol": "string", "side": "string", "capital_usd": "number", "stop_loss": "number"},
        ),
        real_trade_handler,
    )
    registry.register(
        ToolSpec(
            name="evaluate_investment_decision",
            description="Emite veredicto cuantitativo de inversión multi-timeframe (COMPRAR/MANTENER/VENDER), puntuación -100..100, entrada, SL, TP1/TP2, Sharpe y ejecución opcional en Paper.",
            risk_level=RiskLevel.R1,
            side_effects=["quantitative_decision_and_optional_paper"],
            reversible=True,
            verification_strategy="quantitative_investment_decision",
            parameters_schema={"symbol": "string", "capital_usd": "number", "risk_percent": "number", "auto_execute_paper": "boolean"},
        ),
        decision_handler,
        verify_decision,
    )
    registry.register(
        ToolSpec(
            name="scan_market_opportunities",
            description="Escanea múltiples activos globales (cripto, acciones, índices, oro, divisas), detecta régimen de mercado y asigna un portafolio óptimo.",
            risk_level=RiskLevel.R0,
            verification_strategy="multi_asset_portfolio_ranking",
            parameters_schema={"symbols": "array", "capital_usd": "number", "risk_percent": "number"},
        ),
        scanner_handler,
        verify_scanner,
    )
    registry.register(
        ToolSpec(
            name="evaluate_financial_scenario",
            description="Evalúa escenarios financieros integrales (VAN, TIR, Payback, amortización de deuda vs inversión compuesta y fondo de emergencia).",
            risk_level=RiskLevel.R0,
            verification_strategy="financial_npv_irr_decision",
            parameters_schema={"initial_capital": "number", "monthly_cashflow": "number", "horizon_months": "integer", "debt_amount": "number", "debt_apr_pct": "number"},
        ),
        financial_scenario_handler,
        verify_financial,
    )
    registry.register(
        ToolSpec(
            name="simulate_future_scenarios",
            description="Simula escenarios futuros Monte Carlo ('¿Qué podría pasar?'): Alcista P80, Base P50, Bajista P20/VaR95, probabilidad de éxito, plan si-entonces y decisión propia autónoma.",
            risk_level=RiskLevel.R1,
            side_effects=["predictive_simulation_and_optional_paper"],
            reversible=True,
            verification_strategy="monte_carlo_scenario_prediction",
            parameters_schema={"symbol": "string", "horizon_days": "integer", "capital_usd": "number", "auto_execute_paper": "boolean"},
        ),
        predict_handler,
        verify_predict,
    )
