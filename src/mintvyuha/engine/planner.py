"""Planning (FSD section 7.3): turn setups from any strategy into a day plan. Pure functions.

Nothing here knows which strategy produced a setup: it reads only the fields of the contract.
"""
import math
from dataclasses import dataclass

import pandas as pd

from mintvyuha.engine.settings import HorizonSettings
from mintvyuha.strategies.base import Setup


@dataclass(frozen=True)
class Plan:
    symbol: str
    strategy_key: str
    horizon: str
    timeframe: str
    direction: str
    entry: float
    stop: float
    target: float
    qty: int
    risk_per_share: float        # 1R
    score: float
    rank: int
    setup: Setup                 # kept whole for the decision snapshot


def in_universe(daily: pd.DataFrame, s: HorizonSettings) -> bool:
    """Universe filter (PLN-051): price floor and average value traded over the last 20 sessions."""
    if daily.empty:
        return False
    last = daily.tail(20)
    turnover = float((last["close"] * last["volume"]).mean())
    return float(daily["close"].iloc[-1]) >= s.min_price and turnover >= s.min_turnover


def round_to_tick(price: float, tick: float) -> float:
    return round(round(price / tick) * tick, 2)


def build_plans(setups: list[Setup], s: HorizonSettings, open_symbols: frozenset[str] = frozenset(),
                quotas: dict[str, float] | None = None) -> tuple[list[Plan], dict]:
    """Filter, rank and size (PLN-053 to PLN-056): the result is the session's ranked watch-list.

    Cash, position and entry limits are NOT applied here. They are checked by the gate at the moment
    an order is about to be placed (engine/gate.py), so capital is never reserved for a plan that
    may not trigger. Also returns a funnel: how many setups survived each step, and why others dropped.

    `quotas`: strategy key -> the capital allotted to that strategy. Risk and position size are worked
    out on the strategy's own quota (PLN-091). Without it, each strategy is sized on the whole capital.
    """
    funnel = {"setups": len(setups)}
    dropped: list[tuple[str, str]] = []

    def keep(items, test, reason, step):
        kept = []
        for x in items:
            (kept.append(x) if test(x) else dropped.append((x.symbol, reason)))
        funnel[step] = len(kept)
        return kept

    # 1. direction and score
    items = keep(setups, lambda x: s.direction in ("both", x.direction), "direction not traded", "direction")
    items = keep(items, lambda x: s.min_score is None or x.score >= s.min_score, "below minimum score", "score")

    # 2. rank: score first, then the tie-breakers the strategy supplied (higher is better)
    items.sort(key=lambda x: (x.score, *x.ranking_keys), reverse=True)

    # 3. one plan per symbol, and none for a symbol already held (PLN-058)
    seen: set[str] = set()

    def first_for_symbol(x):
        if x.symbol in open_symbols or x.symbol in seen:
            return False
        seen.add(x.symbol)
        return True
    items = keep(items, first_for_symbol, "symbol already planned or held", "one per symbol")

    # 4. size each one (PLN-055, PLN-056)
    plans = []
    for x in items:
        entry, stop = round_to_tick(x.entry, s.tick_size), round_to_tick(x.stop, s.tick_size)
        risk = abs(entry - stop)
        if risk <= 0:
            dropped.append((x.symbol, "entry equals stop after rounding"))
            continue
        quota = (quotas or {}).get(x.strategy_key, s.capital)
        by_risk = math.floor(quota * s.risk_per_trade_pct / 100 / risk)
        by_size = math.floor(quota * s.max_position_pct / 100 / entry)
        qty = min(by_risk, by_size)
        if qty < 1:
            dropped.append((x.symbol, "quantity is zero"))
            continue
        sign = 1 if x.direction == "long" else -1
        target = round_to_tick(entry + sign * s.target_r * risk, s.tick_size)
        plans.append(Plan(x.symbol, x.strategy_key, x.horizon, x.timeframe, x.direction,
                          entry, stop, target, qty, risk, x.score, len(plans) + 1, x))
    funnel["planned"] = len(plans)
    funnel["dropped"] = dropped
    return plans, funnel
