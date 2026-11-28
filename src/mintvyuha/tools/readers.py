"""The agent tools (FSD TOL-002 to TOL-007, TOL-009). Importing this module registers them.

Every function gets `ctx` (who is acting and the run's clock), `c` (a database session that can only see
the acting user's rows) and `a` (the checked arguments). Only `scorecards_write` stores anything, and
none of them can place, cancel or size an order.
"""
from __future__ import annotations

import math
from typing import Literal

import pandas as pd
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from mintvyuha.data import memory
from mintvyuha.config import AGENTS
from mintvyuha.data.bars import BAR_LENGTH, IST, load_for_needs, window_start
from mintvyuha.engine.backtest import run_backtest
from mintvyuha.engine.compare import compare, describe
from mintvyuha.engine.regime import label_sessions
from mintvyuha.engine.settings import settings_from
from mintvyuha.strategies.base import resolve_params
from mintvyuha.engine.variables import build_registry, proposable
from mintvyuha.strategies import registry as strategy_registry
from mintvyuha.tools.base import ToolContext, ToolError, tool

Timeframe = Literal["1D", "1W", "1H", "15M", "5M"]
BARS_PER_DAY = {"1D": 1, "1W": 0.2, "1H": 7, "15M": 25, "5M": 75}


# ----------------------------------------------------------------------------- market data (TOL-002)
class MarketDataArgs(BaseModel):
    symbol: str
    timeframe: Timeframe = "1D"
    bars: int = Field(30, ge=1, le=250, description="how many of the latest closed bars to return")


@tool("market_data", "Closed price bars of one stock, as of the run's clock time.", MarketDataArgs,
      agents=("argus", "clio"))
def market_data(ctx: ToolContext, c, a: MarketDataArgs) -> dict:
    days = math.ceil(a.bars / BARS_PER_DAY[a.timeframe] * 1.6) + 10          # calendar days that surely hold them
    bars = load_for_needs(c, a.symbol, {a.timeframe: days}, ctx.as_of)[a.timeframe].tail(a.bars)
    if bars.empty:
        raise ToolError("no_data", f"no {a.timeframe} bars for {a.symbol} up to {ctx.as_of}")
    return {"symbol": a.symbol, "timeframe": a.timeframe, "as_of": ctx.as_of,
            "bars": bars[["ts", "open", "high", "low", "close", "volume"]].to_dict("records")}


# ----------------------------------------------------------------------------- indicators (TOL-003)
class IndicatorArgs(BaseModel):
    symbol: str


def _average(series: pd.Series, n: int) -> float | None:
    return float(series.tail(n).mean()) if len(series) >= n else None


@tool("indicators", "ATR, moving averages, gap and VWAP of one stock, as of the run's clock time.",
      IndicatorArgs, agents=("argus", "clio"))
def indicators(ctx: ToolContext, c, a: IndicatorArgs) -> dict:
    data = load_for_needs(c, a.symbol, {"1D": 320, "5M": 6}, ctx.as_of)
    daily, intraday = data["1D"], data["5M"]
    if len(daily) < 15:
        raise ToolError("no_data", f"fewer than 15 daily bars for {a.symbol} up to {ctx.as_of}")
    prev_close = daily["close"].shift(1)
    true_range = pd.concat([daily["high"] - daily["low"], (daily["high"] - prev_close).abs(),
                            (daily["low"] - prev_close).abs()], axis=1).max(axis=1)
    last = daily.iloc[-1]
    vwap = None
    if len(intraday):
        session = intraday[intraday["ts"].dt.date == intraday["ts"].iloc[-1].date()]
        typical = (session["high"] + session["low"] + session["close"]) / 3
        if session["volume"].sum() > 0:
            vwap = float((typical * session["volume"]).sum() / session["volume"].sum())
    return {"symbol": a.symbol, "as_of": ctx.as_of, "last_bar": last["ts"].date(), "close": float(last["close"]),
            "atr_14": float(true_range.tail(14).mean()),
            "gap_pct": float((last["open"] / prev_close.iloc[-1] - 1) * 100),
            "sma_20": _average(daily["close"], 20), "sma_50": _average(daily["close"], 50),
            "sma_200": _average(daily["close"], 200), "vwap_last_session": vwap}


# ----------------------------------------------------------------------------- trade journal (TOL-004)
class JournalArgs(BaseModel):
    strategy_key: str | None = None
    symbol: str | None = None
    direction: Literal["long", "short"] | None = None
    exit_reason: str | None = None
    date_from: str | None = Field(None, description="first entry date, YYYY-MM-DD")
    date_to: str | None = Field(None, description="last entry date, YYYY-MM-DD")
    with_snapshot: bool = Field(False, description="include each trade's decision snapshot (the setup and its reasons)")
    limit: int = Field(50, ge=1, le=500)


JOURNAL_SQL = """
    SELECT p.position_id, pl.strategy_key, p.symbol, p.direction, p.qty, pl.session AS plan_session,
           COALESCE(pl.snapshot->'setup'->>'timeframe', 'any') AS timeframe,
           pl.score::float8 AS score, p.entry_price::float8 AS entry_price, p.entry_ts,
           p.initial_stop::float8 AS initial_stop, p.stop::float8 AS final_stop, p.risk_per_share::float8 AS risk_per_share,
           p.exit_price::float8 AS exit_price, p.exit_ts, p.exit_reason, p.sessions_held,
           p.charges::float8 AS charges, p.pnl::float8 AS pnl, p.pnl_r::float8 AS pnl_r, pl.snapshot
    FROM usr.positions p JOIN usr.plans pl USING (plan_id)
    WHERE p.user_id = %(user)s AND p.run_id IS NOT DISTINCT FROM %(run)s AND p.entry_ts <= %(as_of)s
      AND (%(strategy)s::text IS NULL OR pl.strategy_key = %(strategy)s)
      AND (%(symbol)s::text IS NULL OR p.symbol = %(symbol)s)
      AND (%(direction)s::text IS NULL OR p.direction = %(direction)s)
      AND (%(date_from)s::date IS NULL OR (p.entry_ts AT TIME ZONE 'Asia/Kolkata')::date >= %(date_from)s::date)
      AND (%(date_to)s::date IS NULL OR (p.entry_ts AT TIME ZONE 'Asia/Kolkata')::date <= %(date_to)s::date)
    ORDER BY p.entry_ts DESC, p.position_id DESC
"""


def exit_kind(t: dict) -> str | None:
    """How a trade ended, told apart where the plain exit reason cannot: a stop that had already been trailed
    in the trade's favour is a different event from the initial stop being hit."""
    if t["exit_reason"] is None:
        return None
    if t["exit_reason"] != "stop":
        return t["exit_reason"]
    return "trailed_stop" if abs(t["final_stop"] - t["initial_stop"]) > 1e-9 else "initial_stop"


def time_window(entry_ts: pd.Timestamp) -> str:
    """The part of the session a trade was entered in: open (to 10:30), mid (to 14:00) or late."""
    minutes = entry_ts.hour * 60 + entry_ts.minute
    return "open" if minutes < 630 else "mid" if minutes < 840 else "late"


@tool("trade_journal", "The acting user's trades in the run under review, newest first, with a summary.",
      JournalArgs, agents=("clio",))
def trade_journal(ctx: ToolContext, c, a: JournalArgs) -> dict:
    cur = c.execute(JOURNAL_SQL, {"user": ctx.user_id, "run": ctx.source_run_id, "as_of": ctx.as_of,
                                  "strategy": a.strategy_key, "symbol": a.symbol, "direction": a.direction,
                                  "date_from": a.date_from, "date_to": a.date_to})
    names = [d.name for d in cur.description]
    trades = []
    for row in cur.fetchall():
        t = dict(zip(names, row))
        for key in ("entry_ts", "exit_ts"):                            # always shown in India time
            t[key] = None if t[key] is None else pd.Timestamp(t[key]).tz_convert(IST)
        if t["exit_ts"] is not None and t["exit_ts"] > ctx.as_of:      # closed later than the clock: still open then
            t.update(exit_price=None, exit_ts=None, exit_reason=None, pnl=None, pnl_r=None)
        t["status"] = "open" if t["exit_ts"] is None else "closed"
        t["exit_kind"] = exit_kind(t)
        t["time_window"] = time_window(t["entry_ts"])
        if not a.with_snapshot:
            del t["snapshot"]
        if a.exit_reason is None or t["exit_reason"] == a.exit_reason:
            trades.append(t)
    closed = [t for t in trades if t["status"] == "closed"]
    wins = [t for t in closed if t["pnl"] > 0]
    by_reason: dict[str, int] = {}
    by_kind: dict[str, dict] = {}
    for t in closed:
        by_reason[t["exit_reason"]] = by_reason.get(t["exit_reason"], 0) + 1
        k = by_kind.setdefault(t["exit_kind"], {"trades": 0, "total_r": 0.0})
        k["trades"], k["total_r"] = k["trades"] + 1, k["total_r"] + t["pnl_r"]
    by_kind = {name: {"trades": k["trades"], "average_r": round(k["total_r"] / k["trades"], 3)} for name, k in by_kind.items()}
    summary = {"trades": len(trades), "open": len(trades) - len(closed), "closed": len(closed), "wins": len(wins),
               "win_rate_pct": round(100 * len(wins) / len(closed), 1) if closed else None,
               "average_r": round(sum(t["pnl_r"] for t in closed) / len(closed), 3) if closed else None,
               "net_pnl": round(sum(t["pnl"] for t in closed), 2), "by_exit_reason": by_reason,
               "by_exit_kind": by_kind}
    return {"as_of": ctx.as_of, "summary": summary, "trades": trades[:a.limit], "more_not_shown": max(0, len(trades) - a.limit)}


# ----------------------------------------------------------------------------- research memory (TOL-006)
class MemoryArgs(BaseModel):
    query: str = Field(min_length=3)
    record_type: Literal["variable_card", "research_finding", "change_outcome", "incident", "market_event"] | None = None
    variable_id: str | None = None
    strategy: str | None = None
    timeframe: str | None = None
    regime: str | None = None


@tool("research_memory_search", "Search research memory by meaning: shared records and the acting user's own.",
      MemoryArgs, agents=("metis",), needs_db=False)
def research_memory_search(ctx: ToolContext, c, a: MemoryArgs) -> dict:
    hits = memory.search(ctx.user_id, a.query, record_type=a.record_type, variable_id=a.variable_id,
                         strategy=a.strategy, timeframe=a.timeframe, regime=a.regime)
    return {"query": a.query, "hits": [{"id": h.id, "type": h.type, "scope": h.scope, "similarity": h.similarity,
                                        "text": h.text, "variable_id": h.meta.get("variable_id"),
                                        "status": h.meta.get("status"),
                                        "regime": h.meta.get("regime"), "date": h.meta.get("date"),
                                        "evidence_count": h.meta.get("evidence_count")} for h in hits]}


# ----------------------------------------------------------------------------- variable registry (TOL-007)
class RegistryArgs(BaseModel):
    owner: str | None = Field(None, description='"framework" or a strategy key; empty = all')


def _latest(c, table: str, column: str, user_id: int, horizon: str, strategy_key: str | None = None) -> dict:
    """The user's newest saved values, or {} when none are saved yet (the defaults then apply). Reads only."""
    sql = f"SELECT {column} FROM {table} WHERE user_id = %s AND horizon = %s"
    args: list = [user_id, horizon]
    if strategy_key:
        sql, args = sql + " AND strategy_key = %s", args + [strategy_key]
    row = c.execute(sql + " ORDER BY version_no DESC LIMIT 1", args).fetchone()
    return row[0] if row else {}


def _values_in_force(ctx: ToolContext, c) -> tuple[str | None, dict, dict]:
    """(strategy key, its values, the horizon's values) used by the run under review; (None, {}, {}) with no such run.
    A review judges a run by the values that run actually traded with, not by whatever is newest today."""
    row = c.execute(
        "SELECT r.strategy_key, sv.param_values, hv.setting_values FROM usr.runs r "
        "JOIN usr.strategy_versions sv ON sv.version_id = r.strategy_version_id "
        "JOIN usr.horizon_versions hv ON hv.version_id = r.horizon_version_id "
        "WHERE r.user_id = %s AND r.run_id = %s", (ctx.user_id, ctx.source_run_id)).fetchone()
    return row if row else (None, {}, {})


def _user_registry(ctx: ToolContext, c):
    strategy_registry.load_plugins()
    run_strategy, run_params, run_settings = _values_in_force(ctx, c) if ctx.source_run_id is not None else (None, {}, {})
    published = {r[0] for r in c.execute("SELECT strategy_key FROM app.strategy_catalog WHERE status = 'published'")}
    strategies = {}
    for key in strategy_registry.keys():
        if key in published:
            values = run_params if key == run_strategy else _latest(c, "usr.strategy_versions", "param_values",
                                                                    ctx.user_id, ctx.horizon, key)
            strategies[key] = (strategy_registry.get(key), values)
    settings = run_settings if run_strategy is not None else _latest(c, "usr.horizon_versions", "setting_values",
                                                                    ctx.user_id, ctx.horizon)
    return build_registry(ctx.horizon, settings, strategies), settings


@tool("variable_registry", "The values an agent may propose changing, with range, largest step, tier and current value.",
      RegistryArgs, agents=("metis", "themis", "athena"))
def variable_registry(ctx: ToolContext, c, a: RegistryArgs) -> dict:
    variables, _ = _user_registry(ctx, c)
    offered = [v for v in proposable(variables) if a.owner in (None, v["owner"])]
    return {"horizon": ctx.horizon, "variables": offered}


# ----------------------------------------------------------------------------- risk and quota check (TOL-009)
class NoArgs(BaseModel):
    pass


@tool("risk_quota_check", "The risk limits in force and how much of them is used, as of the run's clock time.",
      NoArgs, agents=("themis",))
def risk_quota_check(ctx: ToolContext, c, a: NoArgs) -> dict:
    _, saved = _user_registry(ctx, c)
    s = settings_from(ctx.horizon, saved)
    open_now = c.execute(
        "SELECT count(*) FROM usr.positions WHERE user_id = %s AND run_id IS NOT DISTINCT FROM %s "
        "AND entry_ts <= %s AND (exit_ts IS NULL OR exit_ts > %s)",
        (ctx.user_id, ctx.source_run_id, ctx.as_of, ctx.as_of)).fetchone()[0]
    last_events = c.execute(
        "SELECT DISTINCT ON (strategy_key) strategy_key, kind, session, decided_by FROM usr.strategy_stops "
        "WHERE user_id = %s AND run_id IS NOT DISTINCT FROM %s AND horizon = %s AND session <= %s "
        "ORDER BY strategy_key, session DESC, stop_id DESC",
        (ctx.user_id, ctx.source_run_id, ctx.horizon, ctx.as_of.tz_convert(IST).date())).fetchall()
    frozen = [{"strategy_key": k, "since": session, "decided_by": by} for k, kind, session, by in last_events
              if kind == "stop"]
    return {"as_of": ctx.as_of, "horizon": ctx.horizon,
            "limits": {"capital": s.capital, "risk_per_trade_pct": s.risk_per_trade_pct,
                       "max_position_pct": s.max_position_pct, "max_open_positions": s.max_open_positions,
                       "max_new_entries": s.max_new_entries, "drawdown_stop_pct": s.drawdown_stop_pct,
                       "account_stop_pct": s.account_stop_pct},
            "open_positions": open_now, "open_slots_left": max(0, s.max_open_positions - open_now),
            "frozen": frozen}


# ----------------------------------------------------------------------------- market index (for the regime rules)
class IndexArgs(BaseModel):
    days: int = Field(90, ge=30, le=400, description="calendar days back from the run's clock")


def index_days(c, start: pd.Timestamp, as_of: pd.Timestamp) -> list[dict]:
    """The equal-weight index, one row per session: the median move of all stocks and the running level."""
    rows = c.execute(
        """
        WITH moves AS (
            SELECT (ts AT TIME ZONE 'Asia/Kolkata')::date AS day,
                   close / lag(close) OVER (PARTITION BY symbol ORDER BY ts) - 1 AS move
            FROM market.bars_1d WHERE ts >= %s AND ts <= %s)
        SELECT day, (percentile_cont(0.5) WITHIN GROUP (ORDER BY move))::float8, count(*)
        FROM moves WHERE move IS NOT NULL GROUP BY day ORDER BY day
        """, (start, as_of - BAR_LENGTH["1D"])).fetchall()
    level, days = 100.0, []
    for day, move, stocks in rows[1:]:                    # the first day only has moves for stocks listed mid-window
        level *= 1 + move
        days.append({"day": day, "move_pct": round(move * 100, 3), "level": round(level, 3), "stocks": stocks})
    return days


@tool("market_index", "Equal-weight index of all stocks: each day's median move and the index level, as of the clock.",
      IndexArgs, agents=("argus",))
def market_index(ctx: ToolContext, c, a: IndexArgs) -> dict:
    days = index_days(c, ctx.as_of - pd.Timedelta(days=a.days), ctx.as_of)
    if not days:
        raise ToolError("no_data", f"no daily bars in the {a.days} days up to {ctx.as_of}")
    return {"as_of": ctx.as_of, "days": days}


# ----------------------------------------------------------------------------- data faults (AGT-053)
@tool("data_fault_check", "Trades in the run whose entry price is far from that day's close: a data fault, not a loss.",
      NoArgs, agents=("clio",))
def data_fault_check(ctx: ToolContext, c, a: NoArgs) -> dict:
    limit = AGENTS["data_fault_ratio"]
    rows = c.execute(
        """
        SELECT p.position_id, p.symbol, p.entry_price::float8, d.close::float8
        FROM usr.positions p JOIN market.bars_1d d
          ON d.symbol = p.symbol
         AND (d.ts AT TIME ZONE 'Asia/Kolkata')::date = (p.entry_ts AT TIME ZONE 'Asia/Kolkata')::date
        WHERE p.user_id = %s AND p.run_id IS NOT DISTINCT FROM %s AND p.entry_ts <= %s
          AND abs(d.close / p.entry_price - 1) > %s
        ORDER BY p.position_id
        """, (ctx.user_id, ctx.source_run_id, ctx.as_of, limit)).fetchall()
    return {"rule": f"entry price more than {limit:.0%} away from that day's close",
            "trades": [{"position_id": i, "symbol": s, "entry_price": e, "daily_close": d} for i, s, e, d in rows]}


# ----------------------------------------------------------------------------- scorecard store (TOL-005)
class Scorecard(BaseModel):
    strategy_key: str
    timeframe: str
    side: Literal["long", "short"]
    time_window: Literal["all_day", "open", "mid", "late"]
    trades: int = Field(ge=0)
    wins: int = Field(ge=0)
    win_rate_pct: float
    expectancy_r: float
    band_low_r: float
    band_high_r: float
    flagged: bool
    flag_reason: str | None = None


class ScorecardWriteArgs(BaseModel):
    scorecards: list[Scorecard]


@tool("scorecards_write", "Store this run's scorecards and drift flags.", ScorecardWriteArgs, agents=("clio",),
      writes=True)
def scorecards_write(ctx: ToolContext, c, a: ScorecardWriteArgs) -> dict:
    if ctx.run_id is None:
        raise ToolError("no_run", "scorecards can only be stored inside an agent run")
    session = ctx.as_of.tz_convert(IST).date()
    for s in a.scorecards:
        c.execute(
            "INSERT INTO usr.scorecards (user_id, agent_run_id, session, strategy_key, timeframe, side, time_window, "
            "trades, wins, win_rate_pct, expectancy_r, band_low_r, band_high_r, flagged, flag_reason) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (ctx.user_id, ctx.run_id, session, s.strategy_key, s.timeframe, s.side, s.time_window, s.trades, s.wins,
             s.win_rate_pct, s.expectancy_r, s.band_low_r, s.band_high_r, s.flagged, s.flag_reason))
    return {"stored": len(a.scorecards)}


class ScorecardReadArgs(BaseModel):
    flagged_only: bool = False
    sessions: int = Field(5, ge=1, le=60, description="how many of the latest reviewed sessions to return")


@tool("scorecards_read", "Scorecards of the latest reviewed sessions, newest first.", ScorecardReadArgs,
      agents=("clio",))
def scorecards_read(ctx: ToolContext, c, a: ScorecardReadArgs) -> dict:
    cur = c.execute(
        "SELECT session, strategy_key, timeframe, side, time_window, trades, wins, win_rate_pct::float8 AS win_rate_pct, "
        "expectancy_r::float8 AS expectancy_r, flagged, flag_reason FROM usr.scorecards "
        "WHERE user_id = %s AND session <= %s AND (NOT %s OR flagged) "
        "AND session IN (SELECT DISTINCT session FROM usr.scorecards WHERE user_id = %s AND session <= %s "
        "                ORDER BY session DESC LIMIT %s) "
        "ORDER BY session DESC, strategy_key, time_window",
        (ctx.user_id, ctx.as_of.tz_convert(IST).date(), a.flagged_only, ctx.user_id,
         ctx.as_of.tz_convert(IST).date(), a.sessions))
    names = [d.name for d in cur.description]
    return {"scorecards": [dict(zip(names, r)) for r in cur.fetchall()]}


# ----------------------------------------------------------------------------- proposal store (Athena)
class ProposalArgs(BaseModel):
    variable_id: str
    owner: str
    current_value: float
    new_value: float
    low: float | None = None
    high: float | None = None
    max_step: float | None = None
    tier: Literal["T1", "T2"]
    themis_score: float
    hold_score: float
    margin: float
    applies_when: str
    revert_when: str
    decision_text: str
    evidence: dict
    backtest: dict | None = None


@tool("proposal_write", "Store the one option this run sends the user. It waits for the user's decision.",
      ProposalArgs, agents=("athena",), writes=True)
def proposal_write(ctx: ToolContext, c, a: ProposalArgs) -> dict:
    if ctx.run_id is None:
        raise ToolError("no_run", "a proposal can only be stored inside an agent run")
    if c.execute("SELECT 1 FROM usr.proposals WHERE user_id = %s AND agent_run_id = %s", (ctx.user_id, ctx.run_id)).fetchone():
        raise ToolError("already_sent", "this run has already sent its one option")          # AGT-083
    row = c.execute(
        "INSERT INTO usr.proposals (user_id, agent_run_id, horizon, session, variable_id, owner, current_value, new_value, "
        "low, high, max_step, tier, themis_score, hold_score, margin, applies_when, revert_when, decision_text, evidence, "
        "backtest) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING proposal_id",
        (ctx.user_id, ctx.run_id, ctx.horizon, ctx.as_of.tz_convert(IST).date(), a.variable_id, a.owner, a.current_value,
         a.new_value, a.low, a.high, a.max_step, a.tier, a.themis_score, a.hold_score, a.margin, a.applies_when,
         a.revert_when, a.decision_text, Jsonb(a.evidence), None if a.backtest is None else Jsonb(a.backtest))).fetchone()
    return {"proposal_id": row[0], "status": "waiting"}


# ----------------------------------------------------------------------------- backtest of a change (TOL-008)
class BacktestArgs(BaseModel):
    variable_id: str
    new_value: float


@tool("backtest_change", "Backtest ONE proposed change over the period of the run under review and compare it with that run.",
      BacktestArgs, agents=("themis",))
def backtest_change(ctx: ToolContext, c, a: BacktestArgs) -> dict:
    """The run under review is the baseline, so only the changed version is run. Nothing is stored and no
    parameter is changed: the new value exists only inside this test."""
    run = c.execute(
        "SELECT r.strategy_key, r.horizon, r.date_from, r.date_to, r.summary->>'drawdown_stop', sv.param_values, "
        "hv.setting_values, COALESCE(r.summary->>'price_bars', '5M') FROM usr.runs r JOIN usr.strategy_versions sv ON sv.version_id = r.strategy_version_id "
        "JOIN usr.horizon_versions hv ON hv.version_id = r.horizon_version_id WHERE r.user_id = %s AND r.run_id = %s",
        (ctx.user_id, ctx.source_run_id)).fetchone()
    if run is None:
        raise ToolError("no_run", "there is no stored run under review to compare with")
    strategy_key, horizon, date_from, date_to, stop, param_values, setting_values, price_bars = run
    owner, _, key = a.variable_id.partition(".")
    strategy_registry.load_plugins()
    strategy = strategy_registry.get(strategy_key)
    try:
        if owner == horizon:                                   # a framework setting
            setting_values = {**setting_values, key: a.new_value}
        elif owner == strategy_key:                            # one of the strategy's own parameters
            param_values = {**param_values, key: a.new_value}
        else:
            raise ValueError(f"{a.variable_id} does not belong to this run's horizon or strategy")
        settings = settings_from(horizon, setting_values)
        params = resolve_params(strategy, horizon, param_values)
    except ValueError as problem:
        raise ToolError("bad_change", str(problem)) from None

    clock_day = ctx.as_of.tz_convert(IST).date()               # never test on data after the run's clock
    date_to = min(date_to, clock_day)
    sim, _ = run_backtest(c, strategy_key, horizon, settings, params, date_from, date_to,
                          workers=AGENTS["backtest_workers"], drawdown_stop=(stop != "off"), say=lambda *_: None,
                          price_bars=price_bars)             # the same price bars as the run it is compared with
    variant = [{"entry_date": pd.Timestamp(t.entry_ts).tz_convert(IST).date(), "pnl_r": float(t.pnl_r)} for t in sim.closed]
    baseline = [{"entry_date": d, "pnl_r": r} for d, r in c.execute(
        "SELECT (entry_ts AT TIME ZONE 'Asia/Kolkata')::date, pnl_r::float8 FROM usr.positions "
        "WHERE user_id = %s AND run_id = %s AND status = 'closed' AND exit_ts <= %s",
        (ctx.user_id, ctx.source_run_id, ctx.as_of)).fetchall()]
    regimes = label_sessions(index_days(c, pd.Timestamp(date_from).tz_localize(IST) - pd.Timedelta(days=150), ctx.as_of))
    review_from = window_start(c, clock_day, AGENTS["window_sessions"])
    return {"change": {"variable_id": a.variable_id, "new_value": a.new_value}, "period": {"from": date_from, "to": date_to},
            "comparison": compare(baseline, variant, review_from, regimes)}


# ----------------------------------------------------------------------------- measured results into memory
class FindingArgs(BaseModel):
    result: dict = Field(description="what backtest_change returned")
    strategy: str = "all"


@tool("research_finding_write", "Save a measured backtest of a change into the acting user's research memory.",
      FindingArgs, agents=("themis",), writes=True)
def research_finding_write(ctx: ToolContext, c, a: FindingArgs) -> dict:
    """Later reviews then reason from what was measured, not only from seed records."""
    try:
        text, change = describe(a.result), a.result["change"]
        trades = a.result["comparison"]["overall"]["baseline"]["trades"]
    except (KeyError, TypeError) as problem:
        raise ToolError("bad_result", f"not a backtest result: {problem}") from None
    record = memory.add_record(c, ctx.user_id, type="research_finding", variable_id=change["variable_id"], text=text,
                               source="themis backtest", strategy=a.strategy, timeframe="any", regime="any",
                               record_date=ctx.as_of.tz_convert(IST).date(), evidence_count=trades)
    return {"record_id": record}


# ----------------------------------------------------------------------------- tree store (TOL-010)
class TreeNode(BaseModel):
    key: str
    parent: str | None = None
    level: int = Field(ge=1, le=2)
    kind: Literal["diagnosis", "change", "hold"]
    claim: str | None = None
    variable_id: str | None = None
    new_value: float | None = None
    evidence: list[str] = Field(default_factory=list)
    score: float | None = None
    themis_score: float | None = None
    status: Literal["kept", "pruned"] = "kept"
    reason: str | None = None


class TreeWriteArgs(BaseModel):
    nodes: list[TreeNode]


@tool("tree_write", "Store or update nodes of this review's tree: diagnoses, changes and Hold, with scores and status.",
      TreeWriteArgs, agents=("metis", "themis"), writes=True)
def tree_write(ctx: ToolContext, c, a: TreeWriteArgs) -> dict:
    """A node written again is updated: a later score or a pruning is added without losing what was there."""
    if ctx.run_id is None:
        raise ToolError("no_run", "a tree can only be stored inside an agent run")
    for n in a.nodes:
        c.execute(
            "INSERT INTO usr.tree_nodes (user_id, agent_run_id, node_key, parent_key, level, kind, claim, variable_id, "
            "new_value, evidence, score, themis_score, status, reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (agent_run_id, node_key) DO UPDATE SET "
            "themis_score = COALESCE(EXCLUDED.themis_score, usr.tree_nodes.themis_score), "
            "score = COALESCE(EXCLUDED.score, usr.tree_nodes.score), status = EXCLUDED.status, "
            "reason = COALESCE(EXCLUDED.reason, usr.tree_nodes.reason)",
            (ctx.user_id, ctx.run_id, n.key, n.parent, n.level, n.kind, n.claim, n.variable_id, n.new_value,
             Jsonb(n.evidence), n.score, n.themis_score, n.status, n.reason))
    return {"stored": len(a.nodes)}


@tool("tree_read", "This review's tree: every node with its parent, claim, cited records, scores and status.",
      NoArgs, agents=("metis", "themis", "athena"))
def tree_read(ctx: ToolContext, c, a: NoArgs) -> dict:
    cur = c.execute(
        "SELECT node_key AS key, parent_key AS parent, level, kind, claim, variable_id, new_value::float8 AS new_value, "
        "evidence, score::float8 AS score, themis_score::float8 AS themis_score, status, reason FROM usr.tree_nodes "
        "WHERE user_id = %s AND agent_run_id = %s ORDER BY level, node_id", (ctx.user_id, ctx.run_id))
    names = [d.name for d in cur.description]
    return {"nodes": [dict(zip(names, r)) for r in cur.fetchall()]}
