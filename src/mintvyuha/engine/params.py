"""Seiden strategy parameters (spec section 11). Defaults only; versioned specs come later."""
from dataclasses import dataclass


@dataclass(frozen=True)
class SeidenParams:
    atr_period: int = 14
    leg_min_body_ratio: float = 0.60    # leg: body is at least this share of the range
    leg_min_atr_mult: float = 1.25      # leg: range is at least this many ATRs
    base_max_body_ratio: float = 0.50   # base: body is at most this share of the range
    base_max_atr_mult: float = 1.00     # base: range is at most this many ATRs
