"""Zone life cycle (FSD SDN-040 to SDN-046)."""
import pandas as pd
import pytest

from mintvyuha.strategies.seiden_sd.lifecycle import ZoneState, is_tradeable, zone_state
from mintvyuha.strategies.seiden_sd.zones import Zone

# A demand zone from 98 (far edge) to 100 (near edge); its leg-out is row 1.
DEMAND = Zone("demand", "DBR", 0, 1, 1, None, proximal=100.0, distal=98.0, width=2.0, atr=2.0)
SUPPLY = Zone("supply", "RBD", 0, 1, 1, None, proximal=100.0, distal=102.0, width=2.0, atr=2.0)
FILLER = [(0, 0, 0, 0)] * 2          # rows 0 and 1 stand for the leg-in and leg-out; they are never read


def state_of(zone, rows, delta=0.1):
    """rows: (high, low, close) for each bar after the leg-out."""
    bars = pd.DataFrame(FILLER + [(0, h, l, c) for h, l, c in rows], columns=["open", "high", "low", "close"])
    return zone_state(zone, bars, delta)


def test_fresh_when_price_never_returns():
    assert state_of(DEMAND, [(104, 102, 103), (105, 101, 104)]) == ZoneState("fresh", 0, 0.0, None)


def test_consecutive_touching_bars_are_one_touch():
    s = state_of(DEMAND, [(103, 99.5, 101), (102, 99.0, 101), (104, 101, 103)])
    assert (s.state, s.touches) == ("touched", 1)
    assert s.penetration == pytest.approx(0.5)        # deepest low 99.0 is halfway into a zone 2.0 wide


def test_a_bar_that_does_not_touch_separates_two_touches():
    s = state_of(DEMAND, [(103, 99.5, 101), (104, 101, 103), (103, 99.8, 101)])
    assert s.touches == 2


def test_only_a_close_beyond_the_far_edge_breaks_the_zone():
    wick = state_of(DEMAND, [(101, 97.0, 99.0)])       # low goes through the zone, close comes back
    assert wick.state == "touched" and wick.broken_at is None
    inside_buffer = state_of(DEMAND, [(101, 97.0, 97.95)])   # closes below 98 but not below 98 - 0.1
    assert inside_buffer.state == "touched"
    broken = state_of(DEMAND, [(104, 101, 103), (101, 97.0, 97.8)])
    assert (broken.state, broken.broken_at) == ("broken", 3)


def test_supply_zone_mirrors_demand():
    assert state_of(SUPPLY, [(99, 97, 98)]).state == "fresh"
    touched = state_of(SUPPLY, [(101.0, 98, 99)])
    assert (touched.touches, touched.penetration) == (1, pytest.approx(0.5))
    assert state_of(SUPPLY, [(103, 99, 102.2)]).state == "broken"


def test_tradeable_means_not_broken_and_within_the_touch_limit():
    assert is_tradeable(ZoneState("fresh", 0, 0.0, None), 1)
    assert is_tradeable(ZoneState("touched", 1, 0.2, None), 1)
    assert not is_tradeable(ZoneState("touched", 2, 0.2, None), 1)
    assert not is_tradeable(ZoneState("touched", 1, 0.2, None), 0)
    assert not is_tradeable(ZoneState("broken", 0, 0.0, 5), 1)
