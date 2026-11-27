"""Tools and research memory against the database: each user gets only their own data (FSD TOL-011, KB-008).

Needs the database, so it runs on the server and is skipped where no database answers.
"""
import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import psycopg
import pytest

import mintvyuha.tools.readers  # noqa: F401  (registers the tools)
from mintvyuha.config import PATHS
from mintvyuha.data import memory, store
from mintvyuha.data.db import connect, user_session
from mintvyuha.engine.planner import Plan
from mintvyuha.engine.settings import SWING
from mintvyuha.engine.simulator import Simulator
from mintvyuha.tools.base import ToolContext, call

KEY = "t_tools_strategy"
NAMES = ("t_tools_owner", "t_tools_other")
AFTER = pd.Timestamp("2026-09-02 15:30", tz="Asia/Kolkata")          # after the test trade has closed
DURING = pd.Timestamp("2026-09-01 15:30", tz="Asia/Kolkata")         # while it is still open


def _database_is_ready() -> bool:
    try:
        with connect() as conn:
            conn.execute("SELECT 1 FROM usr.research_records LIMIT 1")
        return True
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _database_is_ready(), reason="database with the research table is not reachable")


def _clean(conn):
    conn.execute("DELETE FROM app.users WHERE username = ANY(%s)", (list(NAMES),))
    conn.execute("DELETE FROM app.strategy_catalog WHERE strategy_key = %s", (KEY,))


def _bars(day, rows):
    ts = pd.date_range(f"{day} 09:15", periods=len(rows), freq="5min", tz="Asia/Kolkata")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"]).assign(ts=ts)


@pytest.fixture(scope="module")
def world():
    """Two users; the owner has one stored run with one trade: in at 100 on 1 Sep, stopped out on 2 Sep."""
    with connect() as conn:
        _clean(conn)
        ids = {n: conn.execute("INSERT INTO app.users (username, role) VALUES (%s, 'trader') RETURNING user_id",
                               (n,)).fetchone()[0] for n in NAMES}
        store.publish_strategy(conn, SimpleNamespace(key=KEY, name="Test strategy", rule_version="0.1"))
    plan = Plan("AAA", KEY, "swing", "1D", "long", 100.0, 98.0, 104.0, 100, 2.0, 8.0, 1, None)
    sim = Simulator(SWING)
    sim.run_session("2026-09-01", [plan], {"AAA": _bars("2026-09-01", [(101, 101.2, 99.9, 100.5)])}, {"AAA": (100.5, 1.0)})
    sim.run_session("2026-09-02", [], {"AAA": _bars("2026-09-02", [(100, 100.2, 97.0, 97.5)])}, {"AAA": (97.5, 1.0)})
    owner = ids[NAMES[0]]
    with user_session(owner) as c:
        sv, _ = store.active_strategy_version(c, owner, KEY, "swing", {"threshold": 7})
        hv, _ = store.active_horizon_version(c, owner, "swing", {"target_r": 2.5})
        account = store.paper_account(c, owner, "swing", SWING.capital)
        run = store.save_run(c, owner, kind="backtest", horizon="swing", strategy_key=KEY, strategy_version_id=sv,
                             horizon_version_id=hv, account_id=account, date_from="2026-09-01", date_to="2026-09-02",
                             started_at=datetime.now(timezone.utc), sim=sim)
    yield SimpleNamespace(owner=owner, other=ids[NAMES[1]], run=run)
    with connect() as conn:
        _clean(conn)


def ctx(user, agent, as_of=AFTER, run=None):
    return ToolContext(user_id=user, agent=agent, as_of=as_of, source_run_id=run)


# ---- trade journal
def test_journal_shows_the_owners_trades_with_a_summary(world):
    out = call(ctx(world.owner, "clio", run=world.run), "trade_journal", {"with_snapshot": True})
    assert out["ok"], out
    (trade,) = out["data"]["trades"]
    assert (trade["symbol"], trade["status"], trade["exit_reason"], trade["strategy_key"]) == ("AAA", "closed", "stop", KEY)
    assert out["data"]["summary"]["closed"] == 1 and out["data"]["summary"]["wins"] == 0
    assert trade["exit_kind"] in ("initial_stop", "trailed_stop") and trade["exit_kind"] in out["data"]["summary"]["by_exit_kind"]
    assert "sizing" in trade["snapshot"]


def test_journal_gives_another_user_nothing(world):
    out = call(ctx(world.other, "clio", run=world.run), "trade_journal")
    assert out["ok"] and out["data"]["trades"] == [] and out["data"]["summary"]["trades"] == 0


def test_journal_respects_the_clock(world):
    out = call(ctx(world.owner, "clio", as_of=DURING, run=world.run), "trade_journal")
    (trade,) = out["data"]["trades"]
    assert trade["status"] == "open" and trade["exit_price"] is None and trade["pnl"] is None
    early = pd.Timestamp("2026-08-31 15:30", tz="Asia/Kolkata")
    assert call(ctx(world.owner, "clio", as_of=early, run=world.run), "trade_journal")["data"]["trades"] == []


# ---- registry and risk
def test_registry_shows_the_users_current_values_and_no_lock_entries(world):
    out = call(ctx(world.owner, "metis"), "variable_registry", {"owner": "framework"})
    assert out["ok"], out
    by_id = {v["id"]: v for v in out["data"]["variables"]}
    assert by_id["swing.target_r"]["current"] == 2.5 and by_id["swing.target_r"]["default"] == 2.0
    assert "swing.capital" not in by_id and all(v["tier"] != "LOCK" for v in by_id.values())
    # a review of a stored run sees the values that run traded with, even after the user has moved on
    with user_session(world.owner) as c:
        store.new_version(c, world.owner, "swing", "framework", "target_r", 3.0, "later change", "t_tools_owner",
                          defaults={"target_r": 2.5})
    latest = call(ctx(world.owner, "metis"), "variable_registry", {"owner": "framework"})["data"]["variables"]
    of_run = call(ctx(world.owner, "metis", run=world.run), "variable_registry", {"owner": "framework"})["data"]["variables"]
    assert {v["id"]: v["current"] for v in latest}["swing.target_r"] == 3.0
    assert {v["id"]: v["current"] for v in of_run}["swing.target_r"] == 2.5
    other = call(ctx(world.other, "metis"), "variable_registry", {"owner": "framework"})
    assert {v["id"]: v for v in other["data"]["variables"]}["swing.target_r"]["current"] == 2.0   # their own: defaults


def test_risk_check_counts_open_positions_at_the_clock(world):
    during = call(ctx(world.owner, "themis", as_of=DURING, run=world.run), "risk_quota_check")
    after = call(ctx(world.owner, "themis", run=world.run), "risk_quota_check")
    assert during["ok"] and during["data"]["open_positions"] == 1 and after["data"]["open_positions"] == 0
    assert after["data"]["limits"]["max_open_positions"] == SWING.max_open_positions and after["data"]["frozen"] == []


# ---- market data
def test_market_data_never_returns_a_bar_later_than_the_clock(world):
    with connect() as conn:
        row = conn.execute("SELECT symbol, ts FROM market.bars_1d ORDER BY ts DESC LIMIT 1").fetchone()
    if row is None:
        pytest.skip("no market data loaded")
    symbol, last = row[0], pd.Timestamp(row[1]).tz_convert("Asia/Kolkata")
    clock = last.normalize() + pd.Timedelta(hours=10)                 # 10:00 on the last day: that day is not closed
    out = call(ctx(world.owner, "argus", as_of=clock), "market_data", {"symbol": symbol, "bars": 5})
    assert out["ok"], out
    assert all(pd.Timestamp(b["ts"]) < last.normalize() for b in out["data"]["bars"])
    assert call(ctx(world.owner, "argus", as_of=clock), "indicators", {"symbol": symbol})["ok"]
    assert call(ctx(world.owner, "argus"), "market_data", {"symbol": "NO_SUCH_SYMBOL"})["error"]["code"] == "no_data"


# ---- research memory
def word_vectors(texts):
    out = []
    for text in texts:
        v = np.zeros(64)
        for word in text.lower().replace(".", " ").split():
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % 64] += 1.0
        out.append((v / (np.linalg.norm(v) or 1.0)).tolist())
    return out


@pytest.fixture
def index(tmp_path, monkeypatch):
    pytest.importorskip("chromadb")
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "seed.yaml").write_text(
        "- {id: FND-001, type: research_finding, variable_id: swing.target_r, strategy: all, timeframe: any, "
        "regime: any, date: 2026-05-31, status: active, text: 'A wider target kept more of each winning trade.'}\n")
    monkeypatch.setitem(PATHS, "vectordb_dir", tmp_path / "vectordb")
    memory.set_embedder(word_vectors)
    memory.index_shared(kb)
    yield
    memory.set_embedder(None)


def test_a_users_record_is_stored_in_their_space_and_found_only_by_them(world, index):
    with user_session(world.owner) as c:
        rid = memory.add_record(c, world.owner, type="change_outcome", variable_id="swing.target_r", source="metis",
                                text="Target raised to 2.5 R for this account; winning trades ran further.")
    assert rid == "OUT-U0001"
    search = {"query": "target winning trades"}
    mine = call(ctx(world.owner, "metis"), "research_memory_search", search)["data"]["hits"]
    theirs = call(ctx(world.other, "metis"), "research_memory_search", search)["data"]["hits"]
    assert {(h["id"], h["scope"]) for h in mine} == {("OUT-U0001", "user"), ("FND-001", "shared")}
    assert {(h["id"], h["scope"]) for h in theirs} == {("FND-001", "shared")}
    with user_session(world.other) as c:                              # and the row itself is invisible to them
        assert c.execute("SELECT count(*) FROM usr.research_records").fetchone()[0] == 0

    with user_session(world.owner) as c:                              # later evidence retires the record (KB-009)
        memory.update_record(c, world.owner, rid, status="superseded")
    assert [h["id"] for h in call(ctx(world.owner, "metis"), "research_memory_search", search)["data"]["hits"]] == ["FND-001"]
    with user_session(world.owner) as c:
        assert memory.reindex_user(c, world.owner) == 1               # the index can always be rebuilt from the rows


# ---- the same tools over MCP (FSD TOL-001, TOL-013)
def test_the_mcp_server_offers_each_agent_only_its_tools_and_refuses_the_rest(world):
    import asyncio
    import json
    import os
    import sys

    pytest.importorskip("mcp")
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def ask(agent):
        server = StdioServerParameters(command=sys.executable, env=dict(os.environ), args=[
            "-m", "mintvyuha.cli", "mcp-serve", "--user", NAMES[0], "--agent", agent, "--run", str(world.run)])
        async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            names = {t.name for t in (await session.list_tools()).tools}
            answer = json.loads((await session.call_tool("trade_journal", {"limit": 5})).content[0].text)
            return names, answer

    names, answer = asyncio.run(ask("argus"))
    assert names == {"market_data", "indicators", "market_index"}
    assert answer["ok"] is False and answer["error"]["code"] == "not_allowed"        # refused by the server, not a prompt
    names, answer = asyncio.run(ask("clio"))
    assert "trade_journal" in names and answer["ok"] and len(answer["data"]["trades"]) == 1
