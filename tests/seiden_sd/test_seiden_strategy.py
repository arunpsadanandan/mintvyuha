"""The plug-in end to end: bars in, setups out (FSD SDN-070 to SDN-076)."""
import pandas as pd
import pytest

from mintvyuha.engine.candles import add_candle_measures
from mintvyuha.strategies.base import check_contract, resolve_params
from mintvyuha.strategies.seiden_sd import STRATEGY

QUIET = [(100.0, 101.0, 99.0, 100.0)] * 14
DROP = (100.0, 100.2, 96.5, 97.2)
PAUSE = (97.2, 97.8, 96.8, 97.4)
RALLY = (97.4, 100.6, 97.3, 100.5)
AFTER = [(100.5, 101.0, 100.0, 100.6)] * 5         # price stays well above the zone


def daily(rows):
    bars = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    bars["volume"] = 1000
    bars.insert(0, "ts", pd.bdate_range("2026-06-01", periods=len(bars), tz="Asia/Kolkata"))
    return bars


def run(rows, **values):
    bars = daily(rows)
    as_of = bars["ts"].iloc[-1] + pd.Timedelta(hours=18)
    params = resolve_params(STRATEGY, "swing", values)
    return STRATEGY.evaluate("TEST", "swing", {"1D": bars}, params, as_of), bars


def test_plug_in_meets_the_contract():
    assert check_contract(STRATEGY) == []


def test_fresh_demand_zone_becomes_a_long_setup():
    candidates, bars = run(QUIET + [DROP, PAUSE, RALLY] + AFTER)
    (c,) = candidates
    s = c["setup"]
    buffer = 0.05 * add_candle_measures(bars)["atr"].iloc[-1]
    assert c["accepted"]
    assert (s.strategy_key, s.symbol, s.horizon, s.timeframe, s.direction) == ("seiden_sd", "TEST", "swing", "1D", "long")
    assert s.entry == pytest.approx(97.4 + buffer)        # near edge plus the buffer
    assert s.stop == pytest.approx(96.5 - buffer)         # far edge minus the buffer
    assert s.reward_to_risk is None                       # no supply zone in the way
    # departure 2 + time at level 2 + freshness 2 + room 2 + curve and trend 0 (no weekly context given)
    assert s.score == 8
    assert s.detail["score_items"] == {"departure": 2, "time_at_level": 2, "freshness": 2,
                                       "reward_to_risk": 2, "curve_and_trend": 0}
    assert (s.detail["pattern"], s.detail["state"], s.detail["curve_place"]) == ("DBR", "fresh", "undefined")
    assert all(r.passed for r in s.reasons)


def test_find_setups_returns_only_accepted_candidates():
    bars = daily(QUIET + [DROP, PAUSE, RALLY] + AFTER)
    as_of = bars["ts"].iloc[-1] + pd.Timedelta(hours=18)
    setups = STRATEGY.find_setups("TEST", "swing", {"1D": bars}, resolve_params(STRATEGY, "swing"), as_of)
    assert [s.direction for s in setups] == ["long"]
    strict = resolve_params(STRATEGY, "swing", {"min_score": 9})
    assert STRATEGY.find_setups("TEST", "swing", {"1D": bars}, strict, as_of) == []


def test_broken_zone_is_not_offered():
    crash = (100.0, 100.2, 95.0, 95.5)                    # closes far below the zone's far edge
    candidates, _ = run(QUIET + [DROP, PAUSE, RALLY] + AFTER + [crash])
    demand = [c for c in candidates if c["setup"].detail["kind"] == "demand"]
    (c,) = demand
    assert not c["accepted"]
    failed = [r.rule for r in c["setup"].reasons if not r.passed]
    assert "zone is active" in failed


def test_zone_older_than_the_scan_window_is_ignored():
    candidates, _ = run(QUIET + [DROP, PAUSE, RALLY] + AFTER * 4, scan_lookback_days=7)
    assert candidates == []


def test_stop_too_far_from_entry_is_rejected():
    # The same candles 80 rupees lower: the zone is as wide as before, but now more than 5% of the price.
    cheap = [(o - 80, h - 80, l - 80, c - 80) for o, h, l, c in QUIET + [DROP, PAUSE, RALLY] + AFTER]
    (c,) = run(cheap)[0]
    assert not c["accepted"]
    failed = [r.rule for r in c["setup"].reasons if not r.passed]
    assert failed == ["stop distance %"]
