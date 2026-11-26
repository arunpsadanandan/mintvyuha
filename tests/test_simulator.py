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
    # the sale money counts in that day's equity: about 100 shares x 100 less small costs, not zero
    assert sim.equity_curve[-1][1] == pytest.approx(sim.cash)
    assert sim.equity_curve[-1][1] > SWING.capital * 0.99


# ---- drawdown stop, per strategy (FSD PLN-090 to PLN-099) ----
# Capital 20,000 and a 10% stop: the line is 18,000. Each losing trade below costs about 2,100.
SMALL = replace(SWING, capital=20_000.0, max_position_pct=100.0, max_new_entries=10)
LOSER = [(100.5, 100.8, 79.0, 79.5)]          # enters at 100 and is stopped at 80 on the same bar
FLAT = [(100.2, 100.5, 99.9, 100.1)]          # enters at 100 and goes nowhere


def lose(sim, day, symbol="AAA", key="any_strategy"):
    p = Plan(symbol, key, "swing", "1D", "long", 100.0, 80.0, 140.0, 100, 20.0, 8.0, 1, None)
    sim.run_session(day, [p], {symbol: bars(day, LOSER)}, {})


def test_stop_freezes_the_strategy_and_its_plans_are_not_sent_to_the_gate():
    sim = Simulator(SMALL)
    lose(sim, DAY1)                                             # equity about 17,960: below the line
    assert sim.strategies["any_strategy"]["frozen"]
    assert [(e["kind"], e["by"]) for e in sim.stop_events] == [("stop", "rule")]
    sim.run_session(DAY2, [plan("BBB")], {"BBB": bars(DAY2, FLAT)}, {})
    assert sim.plan_log[-1]["status"] == "frozen" and "drawdown stop" in sim.plan_log[-1]["status_reason"]
    assert sim.summary()["entries_rejected"] == 0              # no pile of rejected orders: recorded once, as an event
    assert len(sim.stop_events) == 1


def test_open_positions_are_kept_when_their_strategy_is_frozen():
    sim = Simulator(replace(SMALL, capital=40_000.0))
    sim.run_session(DAY1, [plan("KEEP", qty=10)], {"KEEP": bars(DAY1, FLAT)}, {"KEEP": (100.1, 1.0)})
    sim.strategies["any_strategy"]["realised"] = -5_000.0       # as if earlier trades had lost 5,000
    sim.run_session(DAY2, [], {"KEEP": bars(DAY2, FLAT)}, {"KEEP": (100.1, 1.0)})
    assert sim.strategies["any_strategy"]["frozen"] and "KEEP" in sim.open      # frozen, yet still held and managed


def test_only_the_losing_strategy_is_frozen():
    sim = Simulator(replace(SMALL, capital=40_000.0), quotas={"loser": 20_000.0, "other": 20_000.0})
    lose(sim, DAY1, key="loser")
    other = Plan("BBB", "other", "swing", "1D", "long", 100.0, 98.0, 104.0, 100, 2.0, 8.0, 1, None)
    sim.run_session(DAY2, [other], {"BBB": bars(DAY2, FLAT)}, {"BBB": (100.1, 1.0)})
    assert sim.strategies["loser"]["frozen"] and not sim.strategies["other"]["frozen"]
    assert sim.plan_log[-1]["status"] == "entered"


def test_equity_recovery_resumes_only_after_the_cool_off_session_and_with_the_margin():
    sim = Simulator(SMALL)
    book = sim._book("any_strategy")
    book["realised"] = -2_100.0                                  # equity 17,900: below the line of 18,000
    sim._after_close(DAY1, {})
    assert book["frozen"] and book["stopped_on"] == DAY1
    book["realised"] = -1_900.0                                  # 18,100: above the line, but inside the 2% margin
    sim._after_close(DAY2, {})
    assert book["frozen"]
    book["realised"] = -1_500.0                                  # 18,500: above line + 2% of 20,000 = 18,400
    sim._after_close(DAY3, {})
    assert not book["frozen"] and book["reference"] == 20_000.0  # resumed by itself; the reference is unchanged
    assert [(e["kind"], e["by"]) for e in sim.stop_events] == [("stop", "rule"), ("resume", "equity recovery")]


def test_recovery_on_the_stop_day_itself_does_not_resume():
    sim = Simulator(SMALL)
    book = sim._book("any_strategy")
    book["realised"] = -2_100.0
    sim._after_close(DAY1, {})
    book["realised"] = 0.0
    sim._check_stop(DAY1, "any_strategy", book)                  # same day: nothing can lift it
    assert book["frozen"]


def test_agent_or_trader_resume_resets_the_reference_and_not_on_the_stop_day():
    sim = Simulator(SMALL)
    book = sim._book("any_strategy")
    book["realised"] = -2_100.0
    sim._after_close(DAY1, {})
    assert not sim.resume(DAY1, "any_strategy", by="arun")       # refused on the stop day
    sim._after_close(DAY2, {})                                   # the cool-off session passes
    assert sim.resume(DAY2, "any_strategy", by="Athena", note="losses traced to one results-day gap")
    assert not book["frozen"] and book["reference"] == pytest.approx(17_900.0)
    # the new line is 10% below 17,900 = 16,110: a further small loss does not re-freeze
    book["realised"] = -2_500.0
    sim._after_close(DAY3, {})
    assert not book["frozen"]
    assert sim.stop_events[-1]["by"] == "Athena"


def test_account_limit_freezes_every_strategy_and_only_the_owner_lifts_it():
    # two strategies of 20,000 each; quota stops switched far away so only the 20% account limit is in play
    wide = replace(SMALL, capital=40_000.0, drawdown_stop_pct=90.0)
    sim = Simulator(wide, quotas={"one": 20_000.0, "two": 20_000.0})
    sim.cash -= 8_100.0                                          # the account as a whole has lost just over 20%
    sim._after_close(DAY1, {})
    assert sim.account["frozen"] and sim.stop_events[-1]["strategy_key"] == "(account)"
    two = Plan("BBB", "two", "swing", "1D", "long", 100.0, 98.0, 104.0, 10, 2.0, 8.0, 1, None)
    sim.run_session(DAY2, [two], {"BBB": bars(DAY2, FLAT)}, {})
    assert sim.plan_log[-1]["status"] == "frozen" and "account frozen" in sim.plan_log[-1]["status_reason"]
    sim.cash += 8_100.0                                          # equity fully recovers ...
    sim._after_close(DAY3, {})
    assert sim.account["frozen"]                                 # ... but this limit never lifts by itself
    assert not sim.resume_account(DAY1, by="arun")               # and not on the stop day
    assert sim.resume_account(DAY3, by="arun")
    assert not sim.account["frozen"] and sim.account["reference"] == pytest.approx(40_000.0)


def test_stop_can_be_switched_off_for_a_run():
    sim = Simulator(SMALL, drawdown_stop=False)
    lose(sim, DAY1)
    assert not sim.strategies["any_strategy"]["frozen"] and sim.stop_events == []
    assert sim.summary()["drawdown_stop"] == "off"


def test_summary_reports_the_run():
    sim = Simulator(SWING)
    sim.run_session(DAY1, [plan()], {"AAA": bars(DAY1, [(100.5, 100.8, 97.5, 97.8)])}, {})
    s = sim.summary()
    assert (s["sessions"], s["trades_closed"], s["win_rate_pct"], s["exit_reasons"]) == (1, 1, 0.0, {"stop": 1})
    assert s["final_equity"] == pytest.approx(sim.cash) and s["max_drawdown_pct"] > 0
