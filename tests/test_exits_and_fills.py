"""Exit management and paper fills (FSD EXE-002, EXE-004, EXE-012, EXE-019, EXE-030 to EXE-037)."""
from dataclasses import replace

import pytest

from mintvyuha.engine import broker
from mintvyuha.engine.exits import atr_trail, expand_target, ladder_trail
from mintvyuha.engine.settings import INTRADAY, SWING

# A long trade: entry 100, stop 98, so 1R = 2 and the first target (2R) is 104.


def test_atr_trail_follows_the_close_and_never_loosens():
    assert atr_trail("long", 98.0, close=106.0, atr=2.0, s=SWING) == 102.0     # 106 - 2 x 2
    assert atr_trail("long", 102.0, close=103.0, atr=2.0, s=SWING) == 102.0    # 99 would loosen: keep 102
    assert atr_trail("short", 102.0, close=94.0, atr=2.0, s=SWING) == 98.0
    assert atr_trail("short", 98.0, close=97.0, atr=2.0, s=SWING) == 98.0


def test_target_moves_out_once_price_covers_80_percent_of_the_way():
    assert expand_target("long", 100.0, 104.0, 2.0, price=103.0, s=SWING) == 104.0   # 75% of the way: stays
    assert expand_target("long", 100.0, 104.0, 2.0, price=103.2, s=SWING) == 105.0   # 80%: out by 0.5R
    assert expand_target("long", 100.0, 104.0, 2.0, price=106.0, s=SWING) == 108.0   # repeats while price runs
    assert expand_target("short", 100.0, 96.0, 2.0, price=96.8, s=SWING) == 95.0


def test_ladder_moves_to_breakeven_then_one_step_at_a_time():
    assert ladder_trail("long", 100.0, 98.0, 2.0, price=101.0, s=INTRADAY) == 98.0    # 0.5R: below breakeven
    assert ladder_trail("long", 100.0, 98.0, 2.0, price=101.4, s=INTRADAY) == 100.0   # 0.7R: stop to entry
    assert ladder_trail("long", 100.0, 100.0, 2.0, price=102.2, s=INTRADAY) == pytest.approx(100.8)  # 2 steps
    assert ladder_trail("long", 100.0, 100.8, 2.0, price=101.5, s=INTRADAY) == 100.8  # never moves back
    assert ladder_trail("short", 100.0, 102.0, 2.0, price=98.6, s=INTRADAY) == 100.0


def test_ladder_stop_keeps_its_minimum_distance_from_price():
    tight = replace(INTRADAY, min_distance_r=1.0)
    # 1.5R profit would allow 4 steps (100 + 1.6), but the stop must stay 1R (2.0) below the price of 103
    assert ladder_trail("long", 100.0, 100.0, 2.0, price=103.0, s=tight) == pytest.approx(101.0)


def test_entry_order_arms_when_price_is_close():
    assert not broker.is_armed("long", 100.0, price=101.0, s=SWING)     # 1% away
    assert broker.is_armed("long", 100.0, price=100.5, s=SWING)         # within 0.5%
    assert broker.is_armed("short", 100.0, price=99.6, s=SWING)


def test_limit_entry_fills_only_when_price_trades_there():
    assert broker.entry_fill("long", 100.0, bar_open=101.0, bar_high=101.5, bar_low=100.2) is None
    assert broker.entry_fill("long", 100.0, bar_open=101.0, bar_high=101.5, bar_low=99.8) == 100.0
    assert broker.entry_fill("long", 100.0, bar_open=99.0, bar_high=99.5, bar_low=98.5) == 99.0   # gap: better price
    assert broker.entry_fill("short", 100.0, bar_open=99.0, bar_high=100.1, bar_low=98.9) == 100.0


def test_stop_is_taken_before_target_when_one_bar_holds_both():
    reason, price = broker.exit_fill("long", 98.0, 104.0, bar_open=100.0, bar_high=105.0, bar_low=97.0, s=SWING)
    assert reason == "stop" and price == pytest.approx(98.0 * 0.9995)   # with 0.05% slippage


def test_gap_through_the_stop_fills_at_the_open():
    reason, price = broker.exit_fill("long", 98.0, 104.0, bar_open=95.0, bar_high=96.0, bar_low=94.0, s=SWING)
    assert reason == "stop" and price == pytest.approx(95.0 * 0.9995)


def test_target_fill_and_no_exit():
    assert broker.exit_fill("long", 98.0, 104.0, 100.0, 104.5, 99.0, SWING) == ("target", 104.0)
    assert broker.exit_fill("long", 98.0, 104.0, 105.0, 106.0, 104.2, SWING) == ("target", 105.0)   # gap up
    assert broker.exit_fill("long", 98.0, 104.0, 100.0, 103.0, 99.0, SWING) is None
    assert broker.exit_fill("short", 102.0, 96.0, 100.0, 101.0, 95.5, SWING) == ("target", 96.0)


def test_charges_are_a_share_of_traded_value():
    assert broker.charges(200_000, SWING) == pytest.approx(240.0)       # 0.12%
