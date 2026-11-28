"""Backtest of a daily-bar horizon (FSD RPL-010): strategy, planning and paper trading over a date range.

For each session D:  setups as of the close of the session before D  ->  watch-list  ->
price monitor on D's 5-minute bars (entries through the gate, exits)  ->  after-close trailing.
No look-ahead: the strategy never sees D's bars when planning D.
"""
from multiprocessing import Pool
from typing import Any, Callable

import pandas as pd

from mintvyuha.data.bars import (IST, TABLES, load_daily_range, load_session, slice_as_of, trading_days,
                                 weekly_from_daily)
from mintvyuha.engine.candles import add_candle_measures
from mintvyuha.engine.planner import build_plans, in_universe
from mintvyuha.engine.settings import HorizonSettings
from mintvyuha.engine.simulator import Simulator
from mintvyuha.strategies import registry

DAILY_ONLY = {"1D", "1W"}
CLOSE = pd.Timedelta(hours=15, minutes=30)


def _bars_for(daily: pd.DataFrame, needs, as_of: pd.Timestamp) -> dict[str, pd.DataFrame]:
    out = {}
    for n in needs:
        base = slice_as_of(daily, "1D", as_of, n.lookback_days)
        out[n.timeframe] = weekly_from_daily(base, as_of) if n.timeframe == "1W" else base
    return out


def _scan_symbol(task) -> tuple[str, dict[int, list]]:
    """Worker: every session's setups for ONE stock. Runs in a separate process."""
    symbol, daily, cutoffs, key, horizon, params, s = task
    strategy = registry.get(key)
    needs = strategy.timeframes(horizon, params)
    found = {}
    for i, as_of in enumerate(cutoffs):
        if not in_universe(slice_as_of(daily, "1D", as_of, 45), s):
            continue
        setups = strategy.find_setups(symbol, horizon, _bars_for(daily, needs, as_of), params, as_of)
        if setups:
            found[i] = setups
    return symbol, found


PRICE_BARS = ("5M", "15M", "1H")


def close_and_atr(daily: pd.DataFrame, session, period: int = 14) -> tuple[float, float] | None:
    """The session's daily close and the average true range of the last `period` daily bars up to it."""
    as_of = pd.Timestamp(session).tz_localize(IST) + CLOSE
    bars = add_candle_measures(slice_as_of(daily, "1D", as_of, 60), period)
    if bars.empty or bars["ts"].iloc[-1].date() != pd.Timestamp(session).date():
        return None                                           # the stock did not trade that session
    return float(bars["close"].iloc[-1]), float(bars["true_range"].tail(period).mean())


def run_backtest(conn, strategy_key: str, horizon: str, s: HorizonSettings, params: dict[str, Any],
                 date_from, date_to, workers: int = 4, drawdown_stop: bool = True,
                 say: Callable[[str], None] = print, price_bars: str = "5M") -> tuple[Simulator, dict]:
    """`price_bars`: the intraday bars the price monitor steps through to fill entries and exits. 5M is the
    finest stored; 15M or 1H let a period be run for which no 5-minute bars exist, with coarser fills."""
    if price_bars not in PRICE_BARS:
        raise ValueError(f"price bars must be one of {', '.join(PRICE_BARS)}")
    strategy = registry.get(strategy_key)
    needs = strategy.timeframes(horizon, params)
    if {n.timeframe for n in needs} - DAILY_ONLY:
        raise ValueError("this backtest handles horizons planned on daily bars; intraday comes later")

    days = trading_days(conn, pd.Timestamp(date_from) - pd.Timedelta(days=15), date_to)
    sessions = [d for d in days if d >= pd.Timestamp(date_from).date()]
    if not sessions or days.index(sessions[0]) == 0:
        raise ValueError("no trading sessions in that range, or no earlier session to plan from")
    previous = {d: days[days.index(d) - 1] for d in sessions}
    cutoffs = [pd.Timestamp(previous[d]).tz_localize(IST) + CLOSE for d in sessions]

    first, last = conn.execute(f"SELECT min(ts)::date, max(ts)::date FROM {TABLES[price_bars]}").fetchone()
    if first is None or sessions[0] < first or sessions[-1] > last:
        raise ValueError(f"{price_bars} bars are stored from {first} to {last}, which does not cover {sessions[0]} to "
                         f"{sessions[-1]}; choose another period or other price bars (--bars)")

    longest = max(n.lookback_days for n in needs)
    say(f"loading daily bars ({longest} days of history before {sessions[0]}) ...")
    daily = load_daily_range(conn, cutoffs[0] - pd.Timedelta(days=longest + 5),
                             pd.Timestamp(sessions[-1]).tz_localize(IST) + pd.Timedelta(days=1))

    say(f"scanning {len(daily)} stocks x {len(sessions)} sessions with {workers} workers ...")
    tasks = [(sym, bars, cutoffs, strategy_key, horizon, params, s) for sym, bars in daily.items()]
    by_session: list[list] = [[] for _ in sessions]
    with Pool(workers, initializer=registry.load_plugins) as pool:
        for _, found in pool.imap_unordered(_scan_symbol, tasks, chunksize=20):
            for i, setups in found.items():
                by_session[i].extend(setups)

    quotas = {strategy_key: s.capital}            # one strategy: its quota is the whole horizon capital
    sim = Simulator(s, quotas, drawdown_stop)
    funnels = []
    for i, session in enumerate(sessions):
        plans, funnel = build_plans(by_session[i], s, open_symbols=frozenset(sim.open), quotas=quotas)
        funnel.pop("dropped")
        funnels.append({"session": str(session), **funnel})
        symbols = sorted({p.symbol for p in plans} | set(sim.open))
        intraday = load_session(conn, price_bars, session, symbols)
        closes = {}
        for sym in symbols:
            pair = close_and_atr(daily[sym], session) if sym in daily else None
            if pair:
                closes[sym] = pair
        sim.run_session(session, plans, intraday, closes)
        frozen = (" ACCOUNT FROZEN" if sim.account["frozen"]
                  else " FROZEN" if sim.strategies.get(strategy_key, {}).get("frozen") else "")
        say(f"{session}  watch-list {len(plans):3d}  open {len(sim.open):2d}  closed {len(sim.closed):3d}  "
            f"equity {sim.equity_curve[-1][1]:,.0f}{frozen}")
    return sim, {"sessions": [str(d) for d in sessions], "funnels": funnels, "price_bars": price_bars}
