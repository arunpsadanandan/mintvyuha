"""Candle measurements and classification (spec section 3). Pure functions: no database, no clock."""
import pandas as pd

from mintvyuha.engine.params import SeidenParams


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


def classify_candles(bars: pd.DataFrame, params: SeidenParams) -> pd.DataFrame:
    """Add is_leg, is_leg_in, is_base and direction (+1 bullish, -1 bearish, 0 flat). Needs add_candle_measures first."""
    out = bars.copy()
    out["is_leg"] = (out["body_ratio"] >= params.leg_min_body_ratio) & (
        out["range"] >= params.leg_min_atr_mult * out["atr"]
    )
    out["is_leg_in"] = (out["body_ratio"] >= params.leg_min_body_ratio) & (
        out["range"] >= params.leg_in_min_atr_mult * out["atr"]
    )
    out["is_base"] = (
        (out["body_ratio"] <= params.base_max_body_ratio)
        & (out["range"] <= params.base_max_atr_mult * out["atr"])
        & ~out["is_leg"]
    )
    out["direction"] = (out["close"] > out["open"]).astype(int) - (out["close"] < out["open"]).astype(int)
    return out
