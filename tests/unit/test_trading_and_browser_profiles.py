from __future__ import annotations

from jarvis.tools.browser import resolve_chrome_profile
from jarvis.tools.trading import (
    analyze_financial_scenario,
    calculate_position_risk,
    compute_quantitative_decision,
    compute_technical_indicators,
    normalize_ticker_symbol,
    run_predictive_scenarios,
)
from jarvis.tools.visual_agent import (
    normalize_chart_symbol,
    parse_active_window_tab,
    parse_grounding_json,
)


def test_trading_technical_indicators_uptrend_and_all_fields() -> None:
    # 60 synthetic ascending candles -> clear bullish trend
    closes = [100.0 + i * 0.8 + ((i % 3) * 0.15) for i in range(60)]
    highs = [c + 1.2 for c in closes]
    lows = [c - 0.9 for c in closes]
    vols = [1000.0 + i * 20.0 for i in range(60)]

    ind = compute_technical_indicators(closes, highs, lows, vols)
    assert ind["candles_analyzed"] == 60
    assert ind["trend"] == "alcista"
    assert ind["ema_9"] > ind["ema_21"] > ind["ema_50"]
    assert ind["sma_200"] is None
    assert 60.0 <= ind["rsi_14"] <= 100.0
    assert ind["macd_hist"] > -1.0
    assert ind["bollinger_upper"] > ind["bollinger_mid"] > ind["bollinger_lower"]
    assert ind["atr_14"] > 0.0
    assert ind["resistance_recent"] > ind["support_recent"]
    assert ind["relative_volume"] is not None and ind["relative_volume"] > 0.8
    assert normalize_ticker_symbol("oro") == "GC=F"
    assert normalize_ticker_symbol("BTC") == "BTC-USD"


def test_trading_position_risk_and_warnings() -> None:
    safe = calculate_position_risk(
        capital=1000.0,
        risk_percent=1.0,
        entry_price=100.0,
        stop_loss=95.0,
        take_profit=112.0,
    )
    assert safe["direction"] == "LONG"
    assert safe["risk_amount"] == 10.0
    assert safe["position_units"] == 2.0
    assert safe["rr_ratio"] == 2.4
    assert safe["warnings"] == []

    risky = calculate_position_risk(
        capital=1000.0,
        risk_percent=5.0,
        entry_price=100.0,
        stop_loss=90.0,
        take_profit=105.0,
    )
    assert len(risky["warnings"]) >= 2


def test_chrome_profile_resolution_aliases_and_fuzzy_email() -> None:
    fake_profiles = {
        "Default": {"name": "Tu Chrome", "gaia_name": "Richie", "user_name": "richie@unsch.edu.pe"},
        "Profile 1": {"name": "Jhon", "gaia_name": "Jhon", "user_name": "jhonflo296@gmail.com"},
    }
    p_alias = resolve_chrome_profile("chanchito", profiles_map=fake_profiles)
    assert p_alias == ("Profile 1", "jhonflo296@gmail.com")

    p_typo = resolve_chrome_profile("johnflo296@gmail.com", profiles_map=fake_profiles)
    assert p_typo == ("Profile 1", "jhonflo296@gmail.com")

    p_exact = resolve_chrome_profile("jhonflo296@gmail.com", profiles_map=fake_profiles)
    assert p_exact == ("Profile 1", "jhonflo296@gmail.com")


def test_quantitative_decision_bullish_bearish_and_financial_scenarios() -> None:
    # Strong steady uptrend -> BUY / STRONG BUY
    bull_c = [100.0 + i * 1.15 + ((i % 4) * 0.2) for i in range(80)]
    bull_h = [x + 1.4 for x in bull_c]
    bull_lo = [x - 0.8 for x in bull_c]
    bull_v = [1000.0 for _ in range(75)] + [1800.0 for _ in range(5)]
    dec_bull = compute_quantitative_decision(
        "BTC",
        bull_c,
        bull_h,
        bull_lo,
        bull_v,
        closes_1h=[x * 1.001 for x in bull_c[-30:]],
        capital_usd=10000.0,
        risk_percent=1.5,
    )
    assert dec_bull["ok"] is True
    assert dec_bull["conviction_score"] >= 20
    assert "COMPRAR" in dec_bull["verdict"]
    assert dec_bull["stop_loss"] < dec_bull["entry_price"] < dec_bull["take_profit_1"] < dec_bull["take_profit_2"]
    assert dec_bull["risk_metrics"]["sharpe_ratio"] > 0.0
    assert len(dec_bull["thesis"]) >= 3

    # Clear downtrend -> SELL / STRONG SELL
    bear_c = [250.0 - i * 1.3 for i in range(80)]
    bear_h = [x + 0.9 for x in bear_c]
    bear_lo = [x - 1.4 for x in bear_c]
    dec_bear = compute_quantitative_decision("NVDA", bear_c, bear_h, bear_lo, bull_v)
    assert dec_bear["conviction_score"] <= -20
    assert "VENDER" in dec_bear["verdict"] or "EVITAR" in dec_bear["verdict"]

    # Financial scenario 1: expensive debt (28% APR > 10% expected return)
    fin_debt = analyze_financial_scenario(
        {
            "initial_capital": 5000.0,
            "debt_amount": 4000.0,
            "debt_apr_pct": 28.0,
            "expected_investment_return_annual_pct": 10.0,
            "monthly_expenses": 1000.0,
            "current_emergency_fund": 4000.0,
        }
    )
    assert fin_debt["decision"] == "PRIORIZAR PAGO DE DEUDA CARA"
    assert fin_debt["debt_interest_saved"] > 0

    # Financial scenario 2: positive NPV / IRR project
    fin_proj = analyze_financial_scenario(
        {
            "initial_capital": 5000.0,
            "monthly_cashflow": 350.0,
            "horizon_months": 24,
            "discount_rate_annual_pct": 10.0,
            "monthly_expenses": 1000.0,
            "current_emergency_fund": 5000.0,
        }
    )
    assert fin_proj["npv_usd"] is not None and fin_proj["npv_usd"] > 0
    assert fin_proj["irr_annual_pct"] is not None and fin_proj["irr_annual_pct"] > 10.0
    assert "APROBAR" in fin_proj["decision"]


def test_predictive_scenarios_bull_base_bear_and_if_then_plan() -> None:
    bull_c = [100.0 + i * 1.15 + ((i % 4) * 0.25) for i in range(80)]
    bull_h = [x + 1.3 for x in bull_c]
    bull_lo = [x - 0.8 for x in bull_c]
    pred = run_predictive_scenarios("BTC", bull_c, bull_h, bull_lo, horizon_days=30, simulations=600)
    assert pred["ok"] is True
    assert pred["prob_profit_pct"] > 50.0
    assert pred["bull_case"]["target_price"] > pred["base_case"]["target_price"] > pred["bear_case"]["target_price"]
    assert all(k in pred["if_then_plan"] for k in ("if_bull_breakout", "if_pullback", "if_invalidation"))
    assert bool(pred["own_decision"])


def test_visual_agent_symbol_normalization_and_grounding_json() -> None:
    assert normalize_chart_symbol("Tesla") == "TSLA"
    assert normalize_chart_symbol("oro") == "XAUUSD"
    assert normalize_chart_symbol("Bitcoin") == "BTCUSD"

    fenced = '```json\n{"thought": "Buscador superior", "found": true, "x_norm": 250, "y_norm": 500, "element_label": "Search", "suggested_action": "click"}\n```'
    parsed = parse_grounding_json(fenced, 1920, 1080)
    assert parsed["ok"] is True and parsed["found"] is True
    assert parsed["px"] == 480 and parsed["py"] == 540
    assert parsed["element_label"] == "Search"

    not_found = parse_grounding_json('{"thought": "Ausente", "found": false}', 1920, 1080)
    assert not_found["ok"] is True and not_found["found"] is False


def test_parse_active_window_tab_handles_browsers_and_suffixes() -> None:
    wa = parse_active_window_tab("WhatsApp - Google Chrome")
    assert wa["tab_name"] == "WhatsApp" and wa["app"] == "Google Chrome"

    tv = parse_active_window_tab("NVDA 135.40 — TradingView - Google Chrome")
    assert tv["tab_name"] == "NVDA 135.40 — TradingView" and tv["app"] == "Google Chrome"

    ed = parse_active_window_tab("Messenger - Microsoft Edge")
    assert ed["tab_name"] == "Messenger" and ed["app"] == "Microsoft Edge"

    plain = parse_active_window_tab("Bloc de notas")
    assert plain["tab_name"] == "Bloc de notas" and plain["app"] == "Bloc de notas"
