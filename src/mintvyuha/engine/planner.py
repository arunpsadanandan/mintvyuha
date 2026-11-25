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


def build_plans(setups: list[Setup], s: HorizonSettings, *, cash_available: float,
                open_symbols: frozenset[str] = frozenset(), open_count: int = 0) -> tuple[list[Plan], dict]:
    """Filter, rank, size and apply limits (PLN-053 to PLN-059).

    Returns the plans and a funnel: how many setups survived each step, and why each other one was dropped.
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
    sized = []
    for x in items:
        entry, stop = round_to_tick(x.entry, s.tick_size), round_to_tick(x.stop, s.tick_size)
        risk = abs(entry - stop)
        if risk <= 0:
            dropped.append((x.symbol, "entry equals stop after rounding"))
            continue
        by_risk = math.floor(s.capital * s.risk_per_trade_pct / 100 / risk)
        by_size = math.floor(s.capital * s.max_position_pct / 100 / entry)
        qty = min(by_risk, by_size)
        if qty < 1:
            dropped.append((x.symbol, "quantity is zero"))
            continue
        sign = 1 if x.direction == "long" else -1
        target = round_to_tick(entry + sign * s.target_r * risk, s.tick_size)
        sized.append((x, entry, stop, target, qty, risk))
    funnel["sized"] = len(sized)

    # 5. quota: walk down the ranking until a limit is reached (PLN-057)
    plans, cash = [], cash_available
    for x, entry, stop, target, qty, risk in sized:
        if len(plans) >= s.max_new_plans:
            dropped.append((x.symbol, "daily plan limit reached"))
        elif open_count + len(plans) >= s.max_open_positions:
            dropped.append((x.symbol, "open position limit reached"))
        elif qty * entry > cash:
            dropped.append((x.symbol, "not enough cash"))
        else:
            cash -= qty * entry
            plans.append(Plan(x.symbol, x.strategy_key, x.horizon, x.timeframe, x.direction,
                              entry, stop, target, qty, risk, x.score, len(plans) + 1, x))
    funnel["planned"] = len(plans)
    funnel["dropped"] = dropped
    return plans, funnel
