"""Zone life cycle (FSD SDN-040 to SDN-046): fresh, touched or broken. Pure functions."""
from dataclasses import dataclass

import pandas as pd

from mintvyuha.strategies.seiden_sd.zones import Zone


@dataclass(frozen=True)
class ZoneState:
    state: str               # "fresh", "touched" or "broken"
    touches: int             # runs of consecutive touching bars
    penetration: float       # deepest any touch went into the zone: 0 = near edge, 1 = far edge
    broken_at: int | None    # row position of the bar that broke the zone


def zone_state(zone: Zone, bars: pd.DataFrame, delta: float) -> ZoneState:
    """Walk every bar after the leg-out, on the zone's own timeframe. `delta` is the price buffer."""
    high, low, close = (bars[x].to_numpy() for x in ("high", "low", "close"))
    demand = zone.kind == "demand"
    touches, penetration, in_touch = 0, 0.0, False
    for t in range(zone.leg_out + 1, len(bars)):
        if demand:
            touching = low[t] <= zone.proximal
            depth = zone.proximal - low[t]
            broken = close[t] < zone.distal - delta          # a CLOSE beyond the far edge, not a wick
        else:
            touching = high[t] >= zone.proximal
            depth = high[t] - zone.proximal
            broken = close[t] > zone.distal + delta
        if touching:
            if not in_touch:                                  # consecutive touching bars are one touch
                touches += 1
            penetration = max(penetration, depth / zone.width)
        in_touch = touching
        if broken:
            return ZoneState("broken", touches, float(penetration), t)
    return ZoneState("touched" if touches else "fresh", touches, float(penetration), None)


def is_tradeable(state: ZoneState, max_zone_touches: int) -> bool:
    return state.state != "broken" and state.touches <= max_zone_touches
