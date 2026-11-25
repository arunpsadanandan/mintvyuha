"""Seiden parameters (FSD section 6.9): the values the rules use, and their declaration for the catalog."""
from dataclasses import dataclass, fields
from typing import Any

from mintvyuha.strategies.base import ParamDef


@dataclass(frozen=True)
class SeidenParams:
    """Parameter values for ONE timeframe. Defaults are the swing (1D) values."""
    atr_period: int = 14
    leg_min_body_ratio: float = 0.60    # leg: body is at least this share of the range
    leg_min_atr_mult: float = 1.25      # leg: range is at least this many ATRs
    leg_in_min_atr_mult: float = 0.75   # leg-in only: a smaller range is enough
    base_max_body_ratio: float = 0.50   # base: body is at most this share of the range
    base_max_atr_mult: float = 1.00     # base: range is at most this many ATRs
    min_base_candles: int = 1
    max_base_candles: int = 5
    max_zone_width_atr_mult: float = 1.5   # widest zone, in ATRs
    max_zone_touches: int = 1
    gap_min_pct: float = 0.3            # smallest gap out, in percent
    min_score: int = 7
    mid_curve_min_score: int = 8
    min_rr: float = 2.0
    curve_low: float = 0.33
    curve_high: float = 0.67
    buffer_atr_mult: float = 0.05       # entry and stop buffer, in ATRs
    max_stop_pct: float = 5.0           # largest entry-to-stop distance, in percent of entry
    scan_lookback_days: int = 180


MAX_BASE_BY_TIMEFRAME = {"1D": 5, "5M": 12, "15M": 12, "1H": 8, "1W": 4}
CONTEXT_MAX_BASE = {"1H": 8, "1W": 4}          # context timeframes have their own limit (SDN-080)

# Which timeframes each horizon uses: (timeframe, role).
TIMEFRAMES = {
    "swing": (("1D", "setup"), ("1W", "context")),
    "intraday": (("5M", "setup"), ("15M", "setup"), ("1H", "context")),
}
# Days searched for zones where it is not the scan_lookback_days parameter.
FIXED_SCAN_DAYS = {"5M": 14, "15M": 30, "1H": 60, "1W": 365}
# Extra days loaded before the scan window so the first scanned bar already has an ATR.
WARMUP_DAYS = {"1D": 30, "1W": 120, "1H": 5, "15M": 3, "5M": 2}


def params_for(timeframe: str) -> SeidenParams:
    """Default parameters with the base-candle limit of that timeframe."""
    return SeidenParams(max_base_candles=MAX_BASE_BY_TIMEFRAME[timeframe])


def from_values(values: dict[str, Any], timeframe: str) -> SeidenParams:
    """Build the parameters for one timeframe from a user's values (as checked by resolve_params)."""
    known = {f.name for f in fields(SeidenParams)}
    chosen = {k: v for k, v in values.items() if k in known}
    if timeframe in CONTEXT_MAX_BASE:
        chosen["max_base_candles"] = CONTEXT_MAX_BASE[timeframe]
    return SeidenParams(**chosen)


def scan_days(timeframe: str, params: dict[str, Any]) -> int:
    """How many days back a zone may have formed on this timeframe."""
    return int(params["scan_lookback_days"]) if timeframe == "1D" else FIXED_SCAN_DAYS[timeframe]


def _p(key, label, group, unit, swing, intraday, low=None, high=None, step=None, tier="LOCK"):
    return ParamDef(key, label, group, unit, {"swing": swing, "intraday": intraday}, low, high, step, tier)


# FSD SDN-P01 to SDN-P18. Range None = fixed.
PARAM_DEFS = (
    _p("atr_period", "Bars in ATR", "Candles", "bars", 14, 14),
    _p("leg_min_body_ratio", "Leg: body / range", "Candles", "ratio", 0.60, 0.60, 0.50, 0.80, 0.05, "T1"),
    _p("leg_min_atr_mult", "Leg: range / ATR", "Candles", "ATR", 1.25, 1.25, 1.00, 2.00, 0.10, "T1"),
    _p("leg_in_min_atr_mult", "Leg-in only: range / ATR", "Candles", "ATR", 0.75, 0.75, 0.50, 1.25, 0.05, "T2"),
    _p("base_max_body_ratio", "Base: body / range", "Candles", "ratio", 0.50, 0.50, 0.30, 0.60, 0.05, "T1"),
    _p("base_max_atr_mult", "Base: range / ATR", "Candles", "ATR", 1.00, 1.00, 0.50, 1.50, 0.10, "T1"),
    _p("min_base_candles", "Fewest base candles", "Zone", "bars", 1, 1, 1, 2, 1, "T2"),
    _p("max_base_candles", "Most base candles", "Zone", "bars", 5, 12, 3, 12, 1, "T2"),
    _p("scan_lookback_days", "Days searched for zones", "Zone", "days", 180, 30, 7, 365, 30, "T2"),
    _p("max_zone_width_atr_mult", "Widest zone", "Zone", "ATR", 1.5, 1.5, 0.5, 3.0, 0.25, "T1"),
    _p("max_zone_touches", "Touches allowed", "Zone", "touches", 1, 1, 0, 1, 1, "T2"),
    _p("gap_min_pct", "Smallest gap out", "Score", "%", 0.3, 0.3, 0.1, 1.0, 0.1, "T1"),
    _p("min_score", "Score needed to be offered", "Score", "points", 7, 7, 5, 9, 1, "T1"),
    _p("mid_curve_min_score", "Score needed mid-curve", "Score", "points", 8, 8, 7, 10, 1, "T1"),
    _p("min_rr", "Lowest reward to risk", "Score", "R", 2.0, 2.0, 1.5, 3.0, 0.5, "T2"),
    _p("curve_low", "Curve: low threshold", "Score", "ratio", 0.33, 0.33),
    _p("curve_high", "Curve: high threshold", "Score", "ratio", 0.67, 0.67),
    _p("buffer_atr_mult", "Entry and stop buffer", "Entry", "ATR", 0.05, 0.05, 0.02, 0.20, 0.02, "T1"),
    _p("max_stop_pct", "Largest stop distance", "Entry", "%", 5.0, 5.0),
)
