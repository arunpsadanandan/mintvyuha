"""Zone detection and edges (spec sections 4 and 5)."""
import pandas as pd
import pytest

from mintvyuha.engine.candles import add_candle_measures
from mintvyuha.strategies.seiden_sd.candles import classify_candles
from mintvyuha.strategies.seiden_sd.params import SeidenParams, params_for
from mintvyuha.strategies.seiden_sd.zones import detect_zones

# 14 quiet bars (true range 2 each) so the bars after them have an ATR of about 2.
QUIET = [(100.0, 101.0, 99.0, 100.0)] * 14

DROP = (100.0, 100.2, 96.5, 97.2)     # bearish leg: range 3.7, body 2.8
RALLY = (97.4, 100.6, 97.3, 100.5)    # bullish leg: range 3.3, body 3.1
PAUSE = (97.2, 97.8, 96.8, 97.4)      # base: range 1.0, body 0.2


def zones_of(rows, params=SeidenParams()):
    """rows: list of (open, high, low, close) placed after the quiet bars."""
    bars = pd.DataFrame(QUIET + rows, columns=["open", "high", "low", "close"])
    return detect_zones(classify_candles(add_candle_measures(bars), params), params)


def test_drop_base_rally_is_a_demand_zone():
    (z,) = zones_of([DROP, PAUSE, RALLY])
    assert (z.kind, z.pattern, z.base_count) == ("demand", "DBR", 1)
    assert (z.leg_in, z.leg_out) == (14, 16)
    assert z.proximal == pytest.approx(97.4)   # highest body top of the base
    assert z.distal == pytest.approx(96.5)     # lowest low, and it is the leg-in's
    assert z.width == pytest.approx(0.9)


def test_rally_base_rally_ignores_the_leg_in_low():
    rows = [
        (100.0, 103.2, 99.0, 103.0),    # bullish leg-in with a deep low at 99.0
        (103.0, 103.5, 102.6, 103.2),   # base
        (103.2, 106.5, 103.1, 106.4),   # bullish leg-out
    ]
    (z,) = zones_of(rows)
    assert (z.kind, z.pattern) == ("demand", "RBR")
    assert z.proximal == pytest.approx(103.2)
    assert z.distal == pytest.approx(102.6)    # base low, not the leg-in's 99.0


def test_rally_base_drop_is_a_supply_zone():
    rows = [
        (100.0, 103.5, 99.8, 103.0),    # bullish leg-in, high 103.5
        (103.0, 103.4, 102.4, 102.8),   # base
        (102.8, 102.9, 99.6, 99.7),     # bearish leg-out
    ]
    (z,) = zones_of(rows)
    assert (z.kind, z.pattern) == ("supply", "RBD")
    assert z.proximal == pytest.approx(102.8)  # lowest body bottom of the base
    assert z.distal == pytest.approx(103.5)    # highest high, and it is the leg-in's


def test_no_zone_when_the_leg_out_does_not_close_beyond_the_base():
    rows = [
        DROP,
        (99.0, 100.8, 98.8, 99.2),      # base with a high of 100.8
        (97.6, 100.9, 97.5, 100.7),     # bullish leg, but it closes at 100.7, below 100.8
    ]
    assert zones_of(rows) == []


def test_base_candle_limit():
    rows = [DROP, PAUSE, (97.4, 97.9, 96.9, 97.3), RALLY]      # two base candles
    (z,) = zones_of(rows)
    assert z.base_count == 2
    assert zones_of(rows, SeidenParams(max_base_candles=1)) == []
    assert params_for("15M").max_base_candles == 12


def test_zone_wider_than_the_limit_is_discarded():
    assert zones_of([DROP, PAUSE, RALLY], SeidenParams(max_zone_width_atr_mult=0.25)) == []


def test_a_moderate_leg_in_is_enough_but_the_leg_out_stays_strict():
    rows = [
        (100.0, 100.1, 98.1, 98.3),     # bearish, body 85%, range 2.0 = 1.0 ATR: leg-in, not a full leg
        (98.3, 98.8, 97.9, 98.4),       # base
        (98.4, 101.6, 98.3, 101.5),     # full bullish leg-out
    ]
    (z,) = zones_of(rows)
    assert (z.kind, z.pattern) == ("demand", "DBR")
    assert zones_of(rows, SeidenParams(leg_in_min_atr_mult=1.25)) == []   # the old strict rule finds nothing
