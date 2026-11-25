"""Candle measures shared by every strategy: range, body, body ratio, true range, ATR (FSD SDN-010 to SDN-013).

Pure functions: no database, no clock.
"""
import pandas as pd


def add_candle_measures(bars: pd.DataFrame, atr_period: int = 14) -> pd.DataFrame:
    """Add range, body, body_ratio, true_range and atr to the bars of ONE stock on ONE timeframe.

    `bars` must be sorted oldest first, with columns open, high, low, close.
    """
    out = bars.copy()
    out["range"] = out["high"] - out["low"]
    out["body"] = (out["close"] - out["open"]).abs()
    out["body_ratio"] = (out["body"] / out["range"]).where(out["range"] > 0, 0.0)

    prev_close = out["close"].shift(1)
    out["true_range"] = pd.concat(
        [out["range"], (out["high"] - prev_close).abs(), (out["low"] - prev_close).abs()],
        axis=1,
    ).max(axis=1)

    # ATR of a bar = average true range of the bars BEFORE it (the bar itself is excluded).
    out["atr"] = out["true_range"].rolling(atr_period).mean().shift(1)
    return out
