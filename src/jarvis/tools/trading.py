from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry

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


def _ema_series(values: np.ndarray, period: int) -> np.ndarray:
    alpha = 2.0 / (period + 1.0)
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
    if len(closes) < 15 or len(highs) != len(closes) or len(lows) != len(closes):
        raise ValueError("Se requieren al menos 15 velas OHLC consistentes para calcular indicadores.")

    c = np.asarray(closes, dtype=np.float64)
    h = np.asarray(highs, dtype=np.float64)
    lo = np.asarray(lows, dtype=np.float64)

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
    if volumes and len(volumes) == len(closes):
        v = np.asarray(volumes, dtype=np.float64)
        mean_v = float(np.mean(v[-lookback:]))
        if mean_v > 0:
            rel_volume = round(float(v[-1]) / mean_v, 2)

    return {
        "last_price": round(last_price, 4),
        "candles_analyzed": len(closes),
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
    """Fetches real market OHLCV data via Yahoo Finance chart API and computes technical analysis."""
    sym = normalize_ticker_symbol(symbol)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
    try:
        with httpx.Client(
            timeout=8.0,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        ) as client:
            resp = client.get(url, params={"interval": interval, "range": range_period})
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
                closes.append(float(cv))
                highs.append(float(hv))
                lows.append(float(lv))
                vols.append(float(vv or 0.0))

        indicators = compute_technical_indicators(closes, highs, lows, vols)
        return {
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
    if len(closes) < 30:
        raise ValueError("Se requieren al menos 30 velas de cierre para ejecutar backtesting.")

    c = np.asarray(closes, dtype=np.float64)
    ema9 = _ema_series(c, 9)
    ema21 = _ema_series(c, 21)

    cash = initial_capital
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
            spend = cash * (1.0 - fee_rate)
            qty = spend / px
            entry_px = px
            cash = 0.0
        elif qty > 0.0 and (ema9[i] < ema21[i] or rsi > 78.0):
            proceeds = qty * px * (1.0 - fee_rate)
            pnl = proceeds - (qty * entry_px)
            trades.append({
                "entry_idx": i - 1,
                "exit_idx": i,
                "entry": round(entry_px, 4),
                "exit": round(px, 4),
                "pnl": round(pnl, 2),
                "return_pct": round(((px - entry_px) / entry_px) * 100.0, 2),
            })
            cash = proceeds
            qty = 0.0

        equity_curve.append(cash + qty * px)

    final_equity = cash + qty * float(c[-1])
    total_ret_pct = ((final_equity - initial_capital) / initial_capital) * 100.0
    buy_hold_pct = ((float(c[-1]) - float(c[21])) / float(c[21])) * 100.0

    # Max drawdown calculation
    peak = equity_curve[0] if equity_curve else initial_capital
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
        "candles": len(closes),
        "initial_capital": round(initial_capital, 2),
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
        sd_up = side.strip().upper()
        if price <= 0 or usd_amount <= 0:
            raise ValueError("El monto y precio simulado deben ser positivos.")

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
    if capital <= 0 or risk_percent <= 0 or entry_price <= 0 or stop_loss <= 0:
        raise ValueError("Capital, porcentaje de riesgo, entrada y stop_loss deben ser positivos.")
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
