"""The Seiden plug-in as the framework sees it (FSD SDN-001 to SDN-005, SDN-070 to SDN-076)."""
from typing import Any

import pandas as pd

from mintvyuha.engine.candles import add_candle_measures
from mintvyuha.strategies.base import ParamDef, Reason, Setup, TimeframeNeed
from mintvyuha.strategies.seiden_sd import score as sc
from mintvyuha.strategies.seiden_sd.candles import classify_candles
from mintvyuha.strategies.seiden_sd.lifecycle import ZoneState, is_tradeable, zone_state
from mintvyuha.strategies.seiden_sd.params import (PARAM_DEFS, TIMEFRAMES, WARMUP_DAYS, SeidenParams,
                                                    from_values, scan_days)
from mintvyuha.strategies.seiden_sd.zones import Zone, detect_zones


class _Frame:
    """One timeframe, prepared: classified bars, its zones and each zone's state as of the last bar."""

    def __init__(self, timeframe: str, bars: pd.DataFrame, values: dict[str, Any], as_of: pd.Timestamp):
        self.timeframe = timeframe
        self.params: SeidenParams = from_values(values, timeframe)
        self.bars = classify_candles(add_candle_measures(bars, self.params.atr_period), self.params)
        last_atr = self.bars["atr"].iloc[-1] if len(self.bars) else float("nan")
        self.atr = 0.0 if pd.isna(last_atr) else float(last_atr)
        self.delta = self.params.buffer_atr_mult * self.atr                     # SDN-070
        self.zones: list[Zone] = detect_zones(self.bars, self.params)
        self.states: list[ZoneState] = [zone_state(z, self.bars, self.delta) for z in self.zones]
        self.window_start = as_of - pd.Timedelta(days=scan_days(timeframe, values))

    def active_near_edges(self, kind: str) -> list[float]:
        return [z.proximal for z, s in zip(self.zones, self.states) if z.kind == kind and s.state != "broken"]

    def overlaps(self, zone: Zone) -> bool:
        """Does this timeframe hold an active zone of the same type overlapping `zone`'s price range?"""
        lo, hi = sorted((zone.proximal, zone.distal))
        for z, s in zip(self.zones, self.states):
            if z.kind == zone.kind and s.state != "broken":
                zlo, zhi = sorted((z.proximal, z.distal))
                if zlo <= hi and lo <= zhi:
                    return True
        return False


class SeidenStrategy:
    key = "seiden_sd"
    name = "Seiden supply and demand"
    rule_version = "1.2"
    horizons = ("swing", "intraday")
    score_range = (0.0, 10.0)
    exit_mode = "trailing"
    description = {
        "idea": "Price often leaves an area quickly when large orders could not all be filled there. "
                "When price returns, the remaining orders can turn it again.",
        "setup": "A zone is a leg-in candle, one or more small base candles, and a strong leg-out candle "
                 "that closes beyond the base. Zones are scored from 0 to 10.",
        "entry_exit": "Limit entry just inside the zone's near edge; initial stop just beyond its far edge. "
                      "The exit is managed by the horizon's trailing rule.",
        "avoid": "Broken zones, zones touched more than allowed, zones with too little room to the opposing "
                 "zone, and zones against the curve.",
    }

    def param_defs(self) -> tuple[ParamDef, ...]:
        return PARAM_DEFS

    def timeframes(self, horizon: str, params: dict[str, Any]) -> tuple[TimeframeNeed, ...]:
        return tuple(TimeframeNeed(tf, scan_days(tf, params) + WARMUP_DAYS[tf], role)
                     for tf, role in TIMEFRAMES[horizon])

    def chart_marks(self, detail: dict) -> dict:
        """The zone of a stored setup, for the trade page's chart and life cycle (optional part of the contract)."""
        low, high = sorted((float(detail["distal"]), float(detail["proximal"])))
        kind = detail.get("kind", "zone")
        text = (f"{detail.get('pattern', '')} {kind} zone {low:,.2f} to {high:,.2f} · {detail.get('base_count', '?')} base candle(s) · "
                f"{detail.get('state', '')}, {detail.get('touches', 0)} touch(es) before this plan").strip()
        return {"area": {"label": f"{kind.capitalize()} zone", "low": low, "high": high, "from": detail.get("leg_in_at")},
                "events": [{"at": detail.get("leg_out_at"), "title": "Zone formed", "text": text}]}

    def find_setups(self, symbol, horizon, bars, params, as_of) -> list[Setup]:
        return [c["setup"] for c in self.evaluate(symbol, horizon, bars, params, as_of) if c["accepted"]]

    def evaluate(self, symbol: str, horizon: str, bars: dict[str, pd.DataFrame],
                 params: dict[str, Any], as_of: pd.Timestamp) -> list[dict]:
        """Every tradeable-timeframe zone inside its scan window, with its checks. Used for funnels and tests."""
        roles = dict(TIMEFRAMES[horizon])
        frames = {tf: _Frame(tf, b, params, as_of) for tf, b in bars.items() if tf in roles and len(b)}
        context = [f for tf, f in frames.items() if roles[tf] == "context"]
        out = []
        for tf, frame in frames.items():
            if roles[tf] != "setup":
                continue
            price = float(frame.bars["close"].iloc[-1])
            ctx = sc.Context(None, "sideways")
            if context:                                                        # one context timeframe per horizon
                c = context[0]
                ctx = sc.read_context(c.zones, c.states, c.bars, price, c.window_start)
            for zone, state in zip(frame.zones, frame.states):
                if "ts" in frame.bars and pd.Timestamp(zone.formed_at) < frame.window_start:
                    continue                                                   # formed before the scan window
                out.append(self._candidate(symbol, horizon, frame, zone, state, ctx, [frame] + context))
        return out

    def _candidate(self, symbol, horizon, frame: _Frame, zone: Zone, state: ZoneState,
                   ctx: sc.Context, pool: list[_Frame]) -> dict:
        p, long = frame.params, zone.kind == "demand"
        entry = zone.proximal + frame.delta if long else zone.proximal - frame.delta      # SDN-071
        stop = zone.distal - frame.delta if long else zone.distal + frame.delta           # SDN-072
        risk = abs(entry - stop)
        stop_pct = risk / entry * 100

        opposing = [e for f in pool for e in f.active_near_edges("supply" if long else "demand")]
        rr = sc.reward_to_risk(entry, stop, long, opposing)

        departure, departure_detail = sc.departure_points(zone, frame.bars, p)
        time_at_level = sc.time_points(zone.base_count)
        freshness = sc.freshness_points(state)
        room = sc.rr_points(rr, p.min_rr)
        alignment, curve_ok, trend_ok = sc.curve_trend_points(zone.kind, ctx, p)
        total = departure + time_at_level + freshness + room + alignment
        curve_allowed, curve_place = sc.curve_allows(zone.kind, total, ctx, p)

        reasons = (
            Reason("zone is active", state.state, "not broken", state.state != "broken"),
            Reason("touches", state.touches, f"<= {p.max_zone_touches}", is_tradeable(state, p.max_zone_touches)),
            Reason("stop distance %", round(stop_pct, 2), f"<= {p.max_stop_pct}", stop_pct <= p.max_stop_pct),
            Reason("reward to risk", None if rr is None else round(rr, 2), f">= {p.min_rr}",
                   rr is None or rr >= p.min_rr),
            Reason("curve rule", curve_place, "zone type allowed here", curve_allowed),
            Reason("score", total, f">= {p.min_score}", total >= p.min_score),
        )

        i = zone.leg_out
        volume = frame.bars["volume"].to_numpy() if "volume" in frame.bars else None
        before = volume[max(0, i - 20):i] if volume is not None else []
        volume_ratio = float(volume[i] / before.mean()) if len(before) and before.mean() > 0 else 0.0
        formed = pd.Timestamp(zone.formed_at).timestamp() if "ts" in frame.bars else float(i)
        overlap = sum(f.overlaps(zone) for f in pool[1:])
        ts = frame.bars["ts"] if "ts" in frame.bars else None

        setup = Setup(
            strategy_key=self.key, rule_version=self.rule_version, symbol=symbol, horizon=horizon,
            timeframe=frame.timeframe, direction="long" if long else "short",
            entry=float(entry), stop=float(stop), score=float(total), reward_to_risk=rr,
            formed_at=zone.formed_at,
            ranking_keys=(volume_ratio, formed, float(overlap)),                          # SDN-074
            reasons=reasons,
            detail={                                                                       # SDN-075
                "kind": zone.kind, "pattern": zone.pattern, "base_count": zone.base_count,
                "leg_in_at": None if ts is None else ts.iloc[zone.leg_in], "leg_out_at": zone.formed_at,
                "proximal": zone.proximal, "distal": zone.distal, "width": zone.width, "atr": zone.atr,
                "state": state.state, "touches": state.touches, "penetration": round(state.penetration, 3),
                "score_items": {"departure": departure, "time_at_level": time_at_level, "freshness": freshness,
                                "reward_to_risk": room, "curve_and_trend": alignment},
                "departure": departure_detail,
                "curve": None if ctx.curve is None else round(ctx.curve, 3), "curve_place": curve_place,
                "trend": ctx.trend, "curve_aligned": curve_ok, "trend_aligned": trend_ok,
                "buffer": frame.delta,
            },
        )
        return {"setup": setup, "accepted": all(r.passed for r in reasons)}


STRATEGY = SeidenStrategy()
