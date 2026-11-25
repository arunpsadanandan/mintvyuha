"""Zone score (FSD SDN-050 to SDN-066)."""
import pandas as pd
import pytest

from mintvyuha.engine.candles import add_candle_measures
from mintvyuha.strategies.seiden_sd import score as sc
from mintvyuha.strategies.seiden_sd.candles import classify_candles
from mintvyuha.strategies.seiden_sd.lifecycle import ZoneState
from mintvyuha.strategies.seiden_sd.params import SeidenParams
from mintvyuha.strategies.seiden_sd.zones import detect_zones

P = SeidenParams()
QUIET = [(100.0, 101.0, 99.0, 100.0)] * 14
LEG_IN = (100.0, 100.2, 95.0, 96.8)       # bearish, long lower wick: makes the zone 2.0 wide
BASE = (96.8, 97.4, 96.6, 97.0)
LEG_OUT = (97.0, 100.3, 96.9, 100.2)      # range 3.4 = 1.7 zone widths, no gap


def first_zone(rows):
    bars = classify_candles(add_candle_measures(pd.DataFrame(QUIET + rows, columns=["open", "high", "low", "close"])), P)
    return detect_zones(bars, P)[0], bars


def test_departure_one_point_for_a_plain_move_out():
    zone, bars = first_zone([LEG_IN, BASE, LEG_OUT])
    assert zone.width == pytest.approx(2.0)
    points, detail = sc.departure_points(zone, bars, P)
    assert (points, detail["second_leg"]) == (1, False)
    assert detail["range_to_width"] == pytest.approx(1.7)


def test_departure_two_points_when_a_second_leg_follows():
    zone, bars = first_zone([LEG_IN, BASE, LEG_OUT, (100.2, 103.8, 100.1, 103.7)])
    assert sc.departure_points(zone, bars, P)[0] == 2


def test_departure_two_points_for_a_gap_out():
    zone, bars = first_zone([LEG_IN, BASE, (97.5, 100.8, 97.4, 100.7)])     # opens 0.5% above the last close
    points, detail = sc.departure_points(zone, bars, P)
    assert points == 2 and detail["gap_pct"] > P.gap_min_pct


def test_time_at_level():
    assert [sc.time_points(k) for k in (1, 3, 4, 6, 7)] == [2, 2, 1, 1, 0]


def test_freshness():
    assert sc.freshness_points(ZoneState("fresh", 0, 0.0, None)) == 2
    assert sc.freshness_points(ZoneState("touched", 1, 0.3, None)) == 1
    assert sc.freshness_points(ZoneState("touched", 1, 0.6, None)) == 0
    assert sc.freshness_points(ZoneState("touched", 2, 0.1, None)) == 0


def test_reward_to_risk_uses_the_nearest_opposing_zone_ahead():
    assert sc.reward_to_risk(100.0, 98.0, True, [95.0, 103.0, 110.0]) == pytest.approx(1.5)
    assert sc.reward_to_risk(100.0, 102.0, False, [95.0, 91.0, 104.0]) == pytest.approx(2.5)
    assert sc.reward_to_risk(100.0, 98.0, True, [95.0]) is None           # nothing in the way
    assert [sc.rr_points(rr, 2.0) for rr in (None, 3.0, 2.5, 1.9)] == [2, 2, 1, 0]


def test_curve_and_trend_points():
    assert sc.curve_trend_points("demand", sc.Context(0.20, "up"), P) == (2, True, True)
    assert sc.curve_trend_points("demand", sc.Context(0.50, "up"), P) == (1, False, True)
    assert sc.curve_trend_points("supply", sc.Context(0.80, "up"), P) == (1, True, False)
    assert sc.curve_trend_points("demand", sc.Context(None, "sideways"), P) == (0, False, False)


def test_curve_rule():
    assert sc.curve_allows("demand", 7, sc.Context(0.20, "down"), P) == (True, "low")
    assert sc.curve_allows("supply", 9, sc.Context(0.20, "down"), P) == (False, "low")
    assert sc.curve_allows("supply", 7, sc.Context(0.80, "up"), P) == (True, "high")
    assert sc.curve_allows("demand", 8, sc.Context(0.50, "up"), P) == (True, "middle")
    assert sc.curve_allows("demand", 7, sc.Context(0.50, "up"), P) == (False, "middle")     # needs 8 mid-curve
    assert sc.curve_allows("demand", 9, sc.Context(0.50, "sideways"), P) == (False, "middle")  # no trend to follow
    assert sc.curve_allows("supply", 5, sc.Context(None, "sideways"), P) == (True, "undefined")
