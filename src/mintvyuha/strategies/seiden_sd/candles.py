"""Candle classification for the Seiden plug-in: leg, leg-in and base candles (FSD SDN-014 to SDN-017).

Pure functions: no database, no clock.
"""
import pandas as pd

from mintvyuha.strategies.seiden_sd.params import SeidenParams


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
