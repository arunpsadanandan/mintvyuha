"""Zone detection and edges (spec sections 4 and 5). Pure functions: no database, no clock."""
from dataclasses import dataclass

import pandas as pd

from mintvyuha.strategies.seiden_sd.params import SeidenParams

# (leg-in direction, leg-out direction) -> pattern name
PATTERNS = {(-1, 1): "DBR", (1, 1): "RBR", (1, -1): "RBD", (-1, -1): "DBD"}


@dataclass(frozen=True)
class Zone:
    kind: str          # "demand" or "supply"
    pattern: str       # DBR, RBR, RBD or DBD
    leg_in: int        # row position of the leg-in candle
    leg_out: int       # row position of the leg-out candle
    base_count: int    # number of base candles between them
    formed_at: object  # start time of the leg-out candle
    proximal: float    # near edge (entry reference)
    distal: float      # far edge (stop reference)
    width: float
    atr: float         # ATR at the leg-out candle


def detect_zones(bars: pd.DataFrame, params: SeidenParams) -> list[Zone]:
    """Find every zone in the classified bars of ONE stock on ONE timeframe, oldest first."""
    o, h, l, c = (bars[x].to_numpy() for x in ("open", "high", "low", "close"))
    is_leg, is_base = bars["is_leg"].to_numpy(), bars["is_base"].to_numpy()
    is_leg_in = bars["is_leg_in"].to_numpy()
    direction, atr = bars["direction"].to_numpy(), bars["atr"].to_numpy()
    ts = bars["ts"].to_numpy() if "ts" in bars else bars.index.to_numpy()

    zones = []
    for i in range(len(bars)):
        if not is_leg[i]:                       # 1. a zone ends on a leg candle (the leg-out)
            continue
        j = i - 1
        while j >= 0 and is_base[j]:            # 2. walk back over the base candles
            j -= 1
        k = i - 1 - j                           #    k = how many base candles
        if j < 0 or not is_leg_in[j]:           # 3. the bar before the base must be a leg-in
            continue
        if not params.min_base_candles <= k <= params.max_base_candles:
            continue

        base = slice(j + 1, i)
        up = direction[i] == 1
        # 4. breakout: the leg-out must close beyond the whole base
        if up and not c[i] > h[base].max():
            continue
        if not up and not c[i] < l[base].min():
            continue

        # 5. edges. A reversal pattern (DBR, RBD) includes the leg-in in the far edge.
        reversal = direction[j] != direction[i]
        first = j if reversal else j + 1
        if up:
            kind = "demand"
            proximal = max(o[base].max(), c[base].max())   # highest body top in the base
            distal = l[first : i + 1].min()                # lowest low
        else:
            kind = "supply"
            proximal = min(o[base].min(), c[base].min())   # lowest body bottom in the base
            distal = h[first : i + 1].max()                # highest high

        # 6. width limit
        width = abs(proximal - distal)
        if width <= 0 or width > params.max_zone_width_atr_mult * atr[i]:
            continue

        zones.append(Zone(kind, PATTERNS[(int(direction[j]), int(direction[i]))], j, i, k,
                          ts[i], float(proximal), float(distal), float(width), float(atr[i])))
    return zones
