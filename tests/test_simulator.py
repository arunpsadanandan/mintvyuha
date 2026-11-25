"""Paper trading session by session (FSD EXE-002 to EXE-038, PLN-080 to PLN-085). Plans and prices are hand-made."""
from dataclasses import replace

import pandas as pd
import pytest

from mintvyuha.engine.planner import Plan
from mintvyuha.engine.settings import SWING
from mintvyuha.engine.simulator import Simulator

DAY1, DAY2, DAY3 = "2026-09-01", "2026-09-02", "2026-09-03"


def plan(symbol="AAA", entry=100.0, stop=98.0, qty=100, rank=1):
    return Plan(symbol, "any_strategy", "swing", "1D", "long", entry, stop, entry + 2 * (entry - stop),
                qty, entry - stop, 8.0, rank, None)


def bars(day, rows):
    """rows: (open, high, low, close), one per 5-minute bar from 09:15."""
    ts = pd.date_range(f"{day} 09:15", periods=len(rows), freq="5min", tz="Asia/Kolkata")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"]).assign(ts=ts)


def test_a_trade_from_entry_to_trailing_stop():
    sim = Simulator(SWING)
    # day 1: price comes down to the entry at 100, then rallies to 103.4
    sim.run_session(DAY1, [plan()], {"AAA": bars(DAY1, [(101, 101.5, 100.6, 101), (101, 101.2, 99.9, 100.5),
                                                        (100.5, 103.5, 100.4, 103.4)])}, {"AAA": (103.4, 1.0)})
    pos = sim.open["AAA"]
    assert (pos.entry_price, pos.initial_stop, pos.r) == (100.0, 98.0, 2.0)
    assert sim.plan_log[0]["status"] == "entered"
    # 103.4 is 85% of the way to 104, so the target moved out by 0.5R; after the close the stop trails to 103.4 - 2
    assert pos.target == pytest.approx(105.0)
    assert pos.stop == pytest.approx(101.4)
    assert [e["kind"] for e in pos.events] == ["target_moved", "stop_moved"]
    # day 2: price falls through the trailed stop
    sim.run_session(DAY2, [], {"AAA": bars(DAY2, [(103, 103.2, 101.0, 101.2)])}, {"AAA": (101.2, 1.0)})
    (trade,) = sim.closed
    assert (trade.exit_reason, trade.status) == ("stop", "closed")
    assert trade.exit_price == pytest.approx(101.4 * 0.9995)
    assert trade.pnl_r == pytest.approx((101.4 * 0.9995 - 100) / 2)
    assert trade.pnl > 0
    assert sim.cash == pytest.approx(SWING.capital + trade.pnl)        # the cash book balances
    assert [o["source"] for o in sim.orders] == ["plan_entry", "trailing_stop"]


def test_a_plan_whose_price_is_never_reached_is_not_triggered():
    sim = Simulator(SWING)
    sim.run_session(DAY1, [plan()], {"AAA": bars(DAY1, [(103, 104, 102, 103)])}, {})
    assert sim.plan_log[0]["status"] == "not_triggered" and not sim.open and sim.cash == SWING.capital


def test_stop_can_be_hit_on_the_entry_bar():
    sim = Simulator(SWING)
    sim.run_session(DAY1, [plan()], {"AAA": bars(DAY1, [(100.5, 100.8, 97.5, 97.8)])}, {})
    (trade,) = sim.closed
    assert trade.exit_reason == "stop" and trade.pnl < 0


def test_the_gate_refuses_entries_beyond_the_daily_limit_in_rank_order():
    sim = Simulator(replace(SWING, max_new_entries=1))
    day = {s: bars(DAY1, [(100.2, 100.5, 99.9, 100.1)]) for s in ("AAA", "BBB")}
    sim.run_session(DAY1, [plan("BBB", rank=2), plan("AAA", rank=1)], day, {})
    status = {row["plan"].symbol: (row["status"], row["status_reason"]) for row in sim.plan_log}
    assert status == {"AAA": ("entered", None), "BBB": ("rejected", "daily entry limit reached")}
    assert sim.summary()["entries_rejected"] == 1


def test_the_gate_refuses_when_cash_runs_out():
    sim = Simulator(replace(SWING, capital=15_000.0))
    day = {s: bars(DAY1, [(100.2, 100.5, 99.9, 100.1)]) for s in ("AAA", "BBB")}
    sim.run_session(DAY1, [plan("AAA", rank=1), plan("BBB", rank=2)], day, {})      # each needs 10,000
    assert sim.plan_log[1]["status_reason"] == "not enough cash"


def test_no_entry_when_price_opens_beyond_the_stop():
    sim = Simulator(SWING)
    sim.run_session(DAY1, [plan()], {"AAA": bars(DAY1, [(97.0, 97.5, 96.0, 96.5)])}, {})
    assert sim.plan_log[0]["status_reason"] == "opened beyond the stop" and not sim.open


def test_position_is_closed_at_the_holding_limit():
    sim = Simulator(replace(SWING, max_holding_sessions=2))
    quiet = [(100.2, 100.6, 99.9, 100.3)]
    sim.run_session(DAY1, [plan()], {"AAA": bars(DAY1, quiet)}, {"AAA": (100.3, 1.0)})
    sim.run_session(DAY2, [], {"AAA": bars(DAY2, [(100.3, 100.6, 100.1, 100.4)])}, {"AAA": (100.4, 1.0)})
    (trade,) = sim.closed
    assert (trade.exit_reason, trade.sessions_held) == ("max_holding", 2)


def test_drawdown_stop_halts_new_entries():
    sim = Simulator(replace(SWING, capital=20_000.0, drawdown_stop_pct=1.0, max_position_pct=100.0))
    sim.run_session(DAY1, [plan()], {"AAA": bars(DAY1, [(100.5, 100.8, 97.5, 97.8)])}, {})     # loses about 220
    assert sim.halted
    sim.run_session(DAY2, [plan("BBB")], {"BBB": bars(DAY2, [(100.2, 100.5, 99.9, 100.1)])}, {})
    assert sim.plan_log[-1]["status_reason"] == "drawdown stop reached"


def test_summary_reports_the_run():
    sim = Simulator(SWING)
    sim.run_session(DAY1, [plan()], {"AAA": bars(DAY1, [(100.5, 100.8, 97.5, 97.8)])}, {})
    s = sim.summary()
    assert (s["sessions"], s["trades_closed"], s["win_rate_pct"], s["exit_reasons"]) == (1, 1, 0.0, {"stop": 1})
    assert s["final_equity"] == pytest.approx(sim.cash) and s["max_drawdown_pct"] > 0
