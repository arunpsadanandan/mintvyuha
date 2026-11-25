"""Seiden strategy parameters (spec section 11). Defaults only; versioned specs come later."""
from dataclasses import dataclass


@dataclass(frozen=True)
class SeidenParams:
    atr_period: int = 14
    leg_min_body_ratio: float = 0.60    # leg: body is at least this share of the range
    leg_min_atr_mult: float = 1.25      # leg: range is at least this many ATRs
    leg_in_min_atr_mult: float = 0.75   # leg-in only: a smaller range is enough
    base_max_body_ratio: float = 0.50   # base: body is at most this share of the range
    base_max_atr_mult: float = 1.00     # base: range is at most this many ATRs
    min_base_candles: int = 1
    max_base_candles: int = 5              # swing (1D) default
    max_zone_width_atr_mult: float = 1.5   # widest zone, in ATRs


MAX_BASE_BY_TIMEFRAME = {"1D": 5, "5M": 12, "15M": 12, "1H": 8, "1W": 4}


def params_for(timeframe: str) -> SeidenParams:
    """Default parameters with the base-candle limit of that timeframe."""
    return SeidenParams(max_base_candles=MAX_BASE_BY_TIMEFRAME[timeframe])
