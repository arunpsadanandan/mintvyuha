"""Framework candle measures (FSD SDN-010 to SDN-013). No strategy involved."""
import pandas as pd

from mintvyuha.engine.candles import add_candle_measures

QUIET = [(100.0, 101.0, 99.0, 100.0)] * 14      # true range 2 on every bar


def bars(rows):
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"])


def test_atr_is_the_average_of_the_14_bars_before():
    out = add_candle_measures(bars(QUIET + [(100.0, 120.0, 100.0, 119.0)]))
    assert out["atr"].iloc[14] == 2.0            # the huge 15th bar is not in its own ATR
    assert out["atr"].iloc[:14].isna().all()     # fewer than 14 earlier bars: no ATR


def test_body_ratio_is_zero_when_the_bar_has_no_range():
    out = add_candle_measures(bars([(100.0, 100.0, 100.0, 100.0)]))
    assert out["body_ratio"].iloc[0] == 0.0
