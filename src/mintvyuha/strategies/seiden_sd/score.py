"""Zone score, 0 to 10 (FSD SDN-050 to SDN-066): five items worth 0 to 2 points each. Pure functions."""
from dataclasses import dataclass

import pandas as pd

from mintvyuha.strategies.seiden_sd.lifecycle import ZoneState
from mintvyuha.strategies.seiden_sd.params import SeidenParams
from mintvyuha.strategies.seiden_sd.zones import Zone


def departure_points(zone: Zone, bars: pd.DataFrame, params: SeidenParams) -> tuple[int, dict]:
    """How strongly price left the zone (SDN-050, SDN-055, SDN-058)."""
    i, up = zone.leg_out, zone.kind == "demand"
    open_, prev_close = bars["open"].iloc[i], bars["close"].iloc[i - 1]
    gap_pct = (open_ - prev_close) / prev_close * 100 * (1 if up else -1)
    gap = bool(gap_pct > params.gap_min_pct)
    second_leg = bool(                                        # counts only once the next bar has closed
        i + 1 < len(bars)
        and bars["is_leg"].iloc[i + 1]
        and bars["direction"].iloc[i + 1] == bars["direction"].iloc[i]
    )
    ratio = float(bars["range"].iloc[i] / zone.width)
    points = 2 if gap or second_leg or ratio >= 2.0 else 1 if ratio >= 1.0 else 0
    return points, {"gap_pct": round(float(gap_pct), 3), "second_leg": second_leg, "range_to_width": round(ratio, 2)}


def time_points(base_count: int) -> int:
    """Time at level (SDN-051): fewer base candles is better."""
    return 2 if base_count <= 3 else 1 if base_count <= 6 else 0


def freshness_points(state: ZoneState) -> int:
    """Freshness (SDN-052)."""
    if state.touches == 0:
        return 2
    return 1 if state.touches == 1 and state.penetration < 0.5 else 0


def reward_to_risk(entry: float, stop: float, long: bool, opposing_near_edges: list[float]) -> float | None:
    """Room to the nearest active opposing zone in the direction of profit, in R (SDN-056). None = no obstacle."""
    ahead = [e for e in opposing_near_edges if (e > entry if long else e < entry)]
    if not ahead:
        return None
    nearest = min(ahead) if long else max(ahead)
    return float(abs(nearest - entry) / abs(entry - stop))


def rr_points(rr: float | None, min_rr: float) -> int:
    """Reward to risk (SDN-053). Below min_rr scores 0 and the zone is not eligible."""
    if rr is None or rr >= 3.0:
        return 2
    return 1 if rr >= min_rr else 0


@dataclass(frozen=True)
class Context:
    """What the context timeframe says (SDN-060 to SDN-065)."""
    curve: float | None      # 0 = at the demand zone below, 1 = at the supply zone above; None = undefined
    trend: str               # "up", "down" or "sideways"


def read_context(zones: list[Zone], states: list[ZoneState], bars: pd.DataFrame,
                 price: float, window_start) -> Context:
    """Curve position and trend from the context timeframe's zones formed inside its scan window."""
    ts = bars["ts"].to_numpy() if "ts" in bars else None
    inside = [(z, s) for z, s in zip(zones, states)
              if ts is None or window_start is None or pd.Timestamp(z.formed_at) >= window_start]
    supply_above = [z.proximal for z, s in inside if z.kind == "supply" and s.state != "broken" and z.proximal > price]
    demand_below = [z.proximal for z, s in inside if z.kind == "demand" and s.state != "broken" and z.proximal < price]
    curve = None
    if supply_above and demand_below:
        top, bottom = min(supply_above), max(demand_below)
        curve = float((price - bottom) / (top - bottom))
    broken = [(s.broken_at, z.kind) for z, s in inside if s.broken_at is not None]
    trend = "sideways"
    if broken:
        last_kind = max(broken)[1]                             # the most recently broken context zone
        trend = "up" if last_kind == "supply" else "down"
    return Context(curve, trend)


def curve_trend_points(kind: str, ctx: Context, params: SeidenParams) -> tuple[int, bool, bool]:
    """Curve and trend (SDN-054, SDN-066): one point for each the zone is aligned with."""
    demand = kind == "demand"
    curve_ok = ctx.curve is not None and (ctx.curve <= params.curve_low if demand else ctx.curve >= params.curve_high)
    trend_ok = ctx.trend == ("up" if demand else "down")
    return int(curve_ok) + int(trend_ok), bool(curve_ok), bool(trend_ok)


def curve_allows(kind: str, score: int, ctx: Context, params: SeidenParams) -> tuple[bool, str]:
    """The curve rule (SDN-061 to SDN-064). Returns (allowed, where on the curve)."""
    if ctx.curve is None:
        return True, "undefined"
    demand = kind == "demand"
    if ctx.curve <= params.curve_low:
        return demand, "low"
    if ctx.curve >= params.curve_high:
        return not demand, "high"
    with_trend = ctx.trend == ("up" if demand else "down")
    return with_trend and score >= params.mid_curve_min_score, "middle"
