"""Saving a run into a user's space (FSD STF-060 to STF-064, RPL-015, RPL-016, SNP-001 to SNP-004).

Needs the database, so it runs on the server and is skipped where no database answers.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import psycopg
import pytest

from mintvyuha.data import store
from mintvyuha.data.db import connect, user_session
from mintvyuha.engine.planner import Plan
from mintvyuha.engine.settings import SWING
from mintvyuha.engine.simulator import Simulator

KEY = "t_store_strategy"
NAMES = ("t_store_owner", "t_store_other")


def _database_is_ready() -> bool:
    try:
        with connect() as conn:
            conn.execute("SELECT 1 FROM usr.runs LIMIT 1")
        return True
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _database_is_ready(), reason="database with the trading tables is not reachable")


def _clean(conn):
    conn.execute("DELETE FROM app.users WHERE username = ANY(%s)", (list(NAMES),))
    conn.execute("DELETE FROM app.strategy_catalog WHERE strategy_key = %s", (KEY,))


@pytest.fixture(scope="module")
def ids():
    with connect() as conn:
        _clean(conn)
        out = {n: conn.execute("INSERT INTO app.users (username, role) VALUES (%s, 'trader') RETURNING user_id",
                               (n,)).fetchone()[0] for n in NAMES}
        store.publish_strategy(conn, SimpleNamespace(key=KEY, name="Test strategy", rule_version="0.1"))
    yield out
    with connect() as conn:
        _clean(conn)


def _one_trade() -> Simulator:
    """A hand-made plan that enters at 100, sees its target and stop move, and is stopped out next day."""
    plan = Plan("AAA", KEY, "swing", "1D", "long", 100.0, 98.0, 104.0, 100, 2.0, 8.0, 1, None)
    def bars(day, rows):
        ts = pd.date_range(f"{day} 09:15", periods=len(rows), freq="5min", tz="Asia/Kolkata")
        return pd.DataFrame(rows, columns=["open", "high", "low", "close"]).assign(ts=ts)
    sim = Simulator(SWING)
    sim.run_session("2026-09-01", [plan], {"AAA": bars("2026-09-01", [(101, 101.2, 99.9, 100.5), (100.5, 103.5, 100.4, 103.4)])},
                    {"AAA": (103.4, 1.0)})
    sim.run_session("2026-09-02", [], {"AAA": bars("2026-09-02", [(103, 103.2, 101.0, 101.2)])}, {"AAA": (101.2, 1.0)})
    # then the strategy loses enough elsewhere to hit its drawdown stop, and its next plan is frozen
    sim._book(KEY)["realised"] -= 200_000.0
    sim._after_close("2026-09-03", {})
    frozen = Plan("BBB", KEY, "swing", "1D", "long", 50.0, 49.0, 52.0, 10, 1.0, 7.0, 1, None)
    sim.run_session("2026-09-04", [frozen], {}, {})
    return sim


def test_first_use_copies_defaults_in_as_version_1_and_reuses_them(ids):
    uid = ids["t_store_owner"]
    with user_session(uid) as c:
        v1, values = store.active_strategy_version(c, uid, KEY, "swing", {"min_score": 7})
        again, _ = store.active_strategy_version(c, uid, KEY, "swing", {"min_score": 99})
        h1, settings = store.active_horizon_version(c, uid, "swing", {"capital": 1_000_000.0})
        a1 = store.paper_account(c, uid, "swing", 1_000_000.0)
        a2 = store.paper_account(c, uid, "swing", 1_000_000.0)
    assert v1 == again and values == {"min_score": 7}          # the stored version wins over new defaults
    assert settings == {"capital": 1_000_000.0} and a1 == a2


def test_unpublished_strategy_cannot_be_enabled(ids):
    uid = ids["t_store_owner"]
    with pytest.raises(ValueError, match="not published"):
        with user_session(uid) as c:
            store.active_strategy_version(c, uid, "t_no_such_strategy", "swing", {})


def test_a_run_is_saved_whole_and_only_its_owner_sees_it(ids):
    uid, other = ids["t_store_owner"], ids["t_store_other"]
    sim = _one_trade()
    with user_session(uid) as c:
        sv, _ = store.active_strategy_version(c, uid, KEY, "swing", {"min_score": 7})
        hv, _ = store.active_horizon_version(c, uid, "swing", {"capital": 1_000_000.0})
        acct = store.paper_account(c, uid, "swing", 1_000_000.0)
        run_id = store.save_run(c, uid, kind="backtest", horizon="swing", strategy_key=KEY, strategy_version_id=sv,
                                horizon_version_id=hv, account_id=acct, date_from="2026-09-01", date_to="2026-09-02",
                                started_at=datetime.now(timezone.utc), sim=sim)
    with user_session(uid) as c:
        count = lambda t: c.execute(f"SELECT count(*) FROM {t} WHERE run_id = %s", (run_id,)).fetchone()[0]
        assert (count("usr.plans"), count("usr.positions"), count("usr.orders")) == (2, 1, 2)
        assert c.execute("SELECT status FROM usr.plans WHERE run_id = %s AND symbol = 'BBB'", (run_id,)).fetchone()[0] == "frozen"
        stops = c.execute("SELECT kind, decided_by, session::text FROM usr.strategy_stops WHERE run_id = %s", (run_id,)).fetchall()
        assert stops == [("stop", "rule", "2026-09-03")]                 # the stop is recorded once, as an event
        status, reason, pnl_r = c.execute(
            "SELECT status, exit_reason, pnl_r FROM usr.positions WHERE run_id = %s", (run_id,)).fetchone()
        assert (status, reason) == ("closed", "stop") and float(pnl_r) == pytest.approx(sim.closed[0].pnl_r, abs=1e-3)
        kinds = [r[0] for r in c.execute(
            "SELECT e.kind FROM usr.position_events e JOIN usr.positions p USING (position_id) "
            "WHERE p.run_id = %s ORDER BY e.ts", (run_id,))]
        assert kinds == ["target_moved", "stop_moved"]
        assert c.execute("SELECT summary->>'trades_closed' FROM usr.runs WHERE run_id = %s", (run_id,)).fetchone()[0] == "1"
    with user_session(other) as c:
        assert c.execute("SELECT count(*) FROM usr.runs").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM usr.positions").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM usr.strategy_stops").fetchone()[0] == 0
