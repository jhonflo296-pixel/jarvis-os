from __future__ import annotations

from jarvis.tools.browser import resolve_chrome_profile
from jarvis.tools.trading import (
    calculate_position_risk,
    compute_technical_indicators,
    normalize_ticker_symbol,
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
