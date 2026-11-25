"""Candle measurements and classification (spec section 3)."""
import pandas as pd

from mintvyuha.engine.candles import add_candle_measures
from mintvyuha.strategies.seiden_sd.candles import classify_candles
from mintvyuha.strategies.seiden_sd.params import SeidenParams


def make_bars(rows):
    """rows: list of (open, high, low, close)."""
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"])


# 14 quiet bars: each opens at 100, trades 99..101, closes at 100 -> true range 2 every bar.
QUIET = [(100.0, 101.0, 99.0, 100.0)] * 14


def test_atr_excludes_the_current_bar():
    bars = make_bars(QUIET + [(100.0, 120.0, 100.0, 119.0)])   # 15th bar is huge
    out = add_candle_measures(bars)
    assert out["atr"].iloc[14] == 2.0          # average of the 14 quiet bars only
    assert out["true_range"].iloc[14] == 20.0  # the huge bar's own range is not in its ATR


def test_first_14_bars_are_unclassified():
    out = classify_candles(add_candle_measures(make_bars(QUIET)), SeidenParams())
    assert out["atr"].isna().all()
    assert not out["is_leg"].any()
    assert not out["is_base"].any()


def test_leg_base_and_neither():
    bars = make_bars(
        QUIET
        + [
            (100.0, 103.0, 100.0, 102.9),   # range 3 (1.5 ATR), body 2.9 (97%)   -> leg
            (102.9, 103.4, 102.4, 103.0),   # range 1 (0.5 ATR), body 0.1 (10%)   -> base
            (103.0, 106.0, 102.0, 103.2),   # range 4 (big) but body 0.2 (5%)     -> neither
        ]
    )
    out = classify_candles(add_candle_measures(bars), SeidenParams())
    assert bool(out["is_leg"].iloc[14]) and not bool(out["is_base"].iloc[14])
    assert bool(out["is_base"].iloc[15]) and not bool(out["is_leg"].iloc[15])
    assert not bool(out["is_leg"].iloc[16]) and not bool(out["is_base"].iloc[16])


def test_direction():
    bars = make_bars([(100.0, 102.0, 99.0, 101.0), (100.0, 101.0, 98.0, 99.0), (100.0, 101.0, 99.0, 100.0)])
    out = classify_candles(add_candle_measures(bars), SeidenParams())
    assert list(out["direction"]) == [1, -1, 0]
