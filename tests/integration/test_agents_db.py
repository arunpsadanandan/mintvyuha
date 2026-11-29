"""An agent run end to end against the database, with a scripted stand-in for the model (FSD AGT-003 to AGT-012,
AGT-031, AGT-032, AGT-042, AGT-055, LLM-004, LLM-006, LLM-007, ISO).

Needs the database and market data for 1 and 2 Sep 2026; skipped where they are missing.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import psycopg
import pytest

import hashlib

import numpy as np

from mintvyuha.agents import approval, llm
from mintvyuha.config import AGENTS, PATHS
from mintvyuha.data import memory, store
from mintvyuha.data.db import connect, user_session
from mintvyuha.engine.planner import Plan
from mintvyuha.engine.settings import SWING
from mintvyuha.engine.simulator import Simulator
from mintvyuha.graph.supervisor import run_agents
from mintvyuha.strategies import registry
from mintvyuha.strategies.base import TimeframeNeed
from mintvyuha.tools import readers

KEY = "t_agents_strategy"
NAMES = ("t_agents_owner", "t_agents_other")
SESSION = "2026-09-02"
EARLIER = "2026-07-01"


class TestStrategy:
    """Just enough of a strategy for the catalog and the registry: no parameters, no setups."""
    __test__ = False
    key, name, rule_version, horizons, score_range, exit_mode = KEY, "Test strategy", "0.1", ("swing",), (0, 10), "trailing"
    description = {"idea": "", "setup": "", "entry_exit": "", "avoid": ""}

    def param_defs(self):
        return ()

    def timeframes(self, horizon, params):
        return (TimeframeNeed("1D", 30, "setup"),)

    def find_setups(self, symbol, horizon, bars, params, as_of):
        return []


def _ready() -> bool:
    try:
        with connect() as conn:
            conn.execute("SELECT 1 FROM usr.agent_runs LIMIT 1")
            days = conn.execute("SELECT count(DISTINCT ts::date) FROM market.bars_1d "
                                "WHERE ts >= '2026-07-01' AND ts < '2026-09-03'").fetchone()[0]
        return days >= 30
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _ready(), reason="database with agent tables and market data is not reachable")


def _clean(conn):
    conn.execute("DELETE FROM app.users WHERE username = ANY(%s)", (list(NAMES),))
    conn.execute("DELETE FROM app.strategy_catalog WHERE strategy_key = %s", (KEY,))


def _bars(day, rows):
    ts = pd.date_range(f"{day} 09:15", periods=len(rows), freq="5min", tz="Asia/Kolkata")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"]).assign(ts=ts)


@pytest.fixture(scope="module")
def world():
    """The owner has a stored run: three losing trades on 1 Jul, and three entered 1 Sep and stopped out by 2 Sep."""
    with connect() as conn:
        _clean(conn)
        ids = {n: conn.execute("INSERT INTO app.users (username, role) VALUES (%s, 'trader') RETURNING user_id",
                               (n,)).fetchone()[0] for n in NAMES}
        store.publish_strategy(conn, SimpleNamespace(key=KEY, name="Test strategy", rule_version="0.1"))
    registry.register(TestStrategy())                  # the backtest tool looks the run's strategy up by key
    symbols, older = ("T_AAA", "T_BBB", "T_CCC"), ("T_DDD", "T_EEE", "T_FFF")
    make = lambda names: [Plan(s, KEY, "swing", "1D", "long", 100.0, 98.0, 104.0, 100, 2.0, 8.0, i + 1, None)
                          for i, s in enumerate(names)]
    plans = make(symbols)
    sim = Simulator(SWING)
    # three older trades, entered and stopped on 1 Jul: before the review window, so they are the held-out trades
    sim.run_session(EARLIER, make(older), {s: _bars(EARLIER, [(100.5, 100.8, 97.0, 97.5)]) for s in older}, {})
    sim.run_session("2026-09-01", plans, {s: _bars("2026-09-01", [(101, 101.2, 99.9, 100.5)]) for s in symbols},
                    {s: (100.5, 1.0) for s in symbols})
    sim.run_session(SESSION, [], {s: _bars(SESSION, [(100, 100.2, 97.0, 97.5)]) for s in symbols},
                    {s: (97.5, 1.0) for s in symbols})
    owner = ids[NAMES[0]]
    with user_session(owner) as c:
        sv, _ = store.active_strategy_version(c, owner, KEY, "swing", {})
        hv, _ = store.active_horizon_version(c, owner, "swing", {})
        account = store.paper_account(c, owner, "swing", SWING.capital)
        run = store.save_run(c, owner, kind="backtest", horizon="swing", strategy_key=KEY, strategy_version_id=sv,
                             horizon_version_id=hv, account_id=account, date_from=EARLIER, date_to=SESSION,
                             started_at=datetime.now(timezone.utc), sim=sim)
        trade_ids = [r[0] for r in c.execute("SELECT position_id FROM usr.positions WHERE entry_ts >= '2026-09-01' ORDER BY 1")]
    yield SimpleNamespace(owner=owner, other=ids[NAMES[1]], run=run, trade_ids=trade_ids)
    registry.unregister(KEY)
    with connect() as conn:
        _clean(conn)


@pytest.fixture
def small(world, monkeypatch, tmp_path):
    """Three trades are enough to judge in these tests; each test starts with no earlier agent runs."""
    for key, value in {"min_trades": 3, "min_sessions": 1, "min_slice_trades": 3, "backtest_min_trades": 3}.items():
        monkeypatch.setitem(AGENTS, key, value)
    monkeypatch.setattr(readers, "run_backtest", backtest_giving(+0.5))      # the change helps the held-out trades
    monkeypatch.setitem(PATHS, "traces_dir", tmp_path)
    pytest.importorskip("chromadb")                    # Metis needs research memory: a small one, built here
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "seed.yaml").write_text(SEEDS)
    monkeypatch.setitem(PATHS, "vectordb_dir", tmp_path / "vectordb")
    memory.set_embedder(word_vectors)
    memory.index_shared(kb)
    with user_session(world.owner) as c:
        c.execute("DELETE FROM usr.agent_runs WHERE user_id = %s", (world.owner,))
        c.execute("DELETE FROM usr.llm_calls WHERE user_id = %s", (world.owner,))
        c.execute("DELETE FROM usr.agent_settings WHERE user_id = %s", (world.owner,))
        c.execute("DELETE FROM usr.research_records WHERE user_id = %s", (world.owner,))
        c.execute("DELETE FROM usr.horizon_versions WHERE user_id = %s AND version_no > 1", (world.owner,))
    yield
    llm.set_transport(None)
    memory.set_embedder(None)


def backtest_giving(held_out_r):
    """Stand-in for the real backtest (which needs market data for the test symbols): the three held-out
    trades end at `held_out_r` each, the three in the review window are unchanged."""
    def run(conn, strategy_key, horizon, settings, params, date_from, date_to, **options):
        assert settings.target_r == 2.5 and str(date_to) == SESSION         # the change is applied; the clock is kept
        at = lambda day: pd.Timestamp(f"{day} 09:20", tz="Asia/Kolkata")
        closed = ([SimpleNamespace(entry_ts=at(EARLIER), pnl_r=held_out_r)] * 3
                  + [SimpleNamespace(entry_ts=at("2026-09-01"), pnl_r=-0.775)] * 3)
        return SimpleNamespace(closed=closed), {}
    return run


SEEDS = """
- {id: FND-001, type: research_finding, variable_id: swing.target_r, strategy: all, timeframe: any, regime: any,
   date: 2026-05-31, status: active, evidence_count: 40, text: "Every trade stopped out the next session in volatile markets."}
- {id: OUT-001, type: change_outcome, variable_id: swing.target_r, strategy: all, timeframe: any, regime: any,
   date: 2026-06-30, status: active, evidence_count: 12, text: "Initial target raised to 2.5 R and the average result improved."}
"""


def word_vectors(texts):
    """Stand-in embedding: each word switches on one of 64 slots."""
    out = []
    for text in texts:
        v = np.zeros(64)
        for word in text.lower().replace(".", " ").split():
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % 64] += 1.0
        out.append((v / (np.linalg.norm(v) or 1.0)).tolist())
    return out


def script(*answers):
    """The model's answers, in order. A call beyond the script fails the test."""
    queue = list(answers)
    llm.set_transport(lambda messages: llm.Reply(queue.pop(0), prompt_tokens=120, completion_tokens=30,
                                                 cost_usd=0.0002, provider="scripted"))
    return queue


REGIME = '{"summary": "Quiet, range-bound market.", "watch_for": ["a break of the 20-day average"]}'
LOOK = '{"thought": "see how the trades ended", "action": {"tool": "trade_journal", "args": {"limit": 5}}, "finding": null}'


def finding(ids, pattern="threshold"):
    return ('Answer: {"thought": "all three hit the stop within a day", "action": null, "finding": {"pattern": "%s", '
            '"summary": "Every trade was stopped out the next session.", "evidence": ["3 of 3 trades hit the stop"], '
            '"trade_ids": %s}}' % (pattern, ids))


L1 = ('{"diagnoses": [{"name": "regime_shift", "claim": "volatile market stops trades out", "evidence": ["FND-001"], '
      '"reasoning": "matches the finding", "score": 0.8}, {"name": "random_variance", "claim": "chance", "evidence": [], "score": 0.2}]}')
L2 = ('{"changes": [{"diagnosis": "regime_shift", "variable_id": "swing.target_r", "new_value": 2.5, "applies_when": '
      '"high volatility only", "revert_when": "volatility back to normal", "claim": "a wider target helped before", '
      '"evidence": ["OUT-001", "OUT-999"], "score": 0.7}, {"diagnosis": "regime_shift", "variable_id": "swing.target_r", '
      '"new_value": 3.5, "applies_when": "always", "revert_when": "never", "claim": "go further", "evidence": ["OUT-001"], "score": 0.9}]}')


NOTHING_NEW = '{"changes": []}'          # Metis's answer in the revision round when it has nothing better

VERDICT = ('{"scores": [{"option": "C1", "evidence_support": 0.8, "regime_fit": 0.8, "contradiction": 0.1, "risk": 0.3, '
           '"note": "supported"}, {"option": "hold", "evidence_support": 0.3, "regime_fit": 0.5, "contradiction": 0.5, '
           '"risk": 0.2, "note": "weak"}]}')            # C1 scores 0.80, Hold 0.49


def rows(user, sql, *args):
    with user_session(user) as c:
        return c.execute(sql, args).fetchall()


def test_a_full_review_ends_in_a_finding_with_every_step_recorded(world, small):
    left = script(REGIME, LOOK, finding(world.trade_ids[:2] + [987654321]), L1, L2, VERDICT)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "proposal" and out["regime"] and out["llm_calls"] == 6 and left == []
    assert out["cost_usd"] == pytest.approx(0.0012)

    (state,) = rows(world.owner, "SELECT state FROM usr.agent_runs WHERE agent_run_id = %s", out["agent_run_id"])[0]
    assert state["finding"]["trade_ids"] == world.trade_ids[:2]          # the invented ID was dropped by code
    assert state["finding"]["ids_dropped"] == 1 and state["finding"]["pattern"] == "threshold"
    assert state["flagged"]["time_window"] == "all_day" and state["flagged"]["expectancy_r"] < -0.5

    (candidate,) = state["candidates"]                                  # Metis: one change passed the code checks
    assert (candidate["variable_id"], candidate["new_value"], candidate["current"]) == ("swing.target_r", 2.5, 2.0)
    assert candidate["evidence"] == ["OUT-001"] and candidate["ids_dropped"] == 1
    pruned = [n for n in state["tree"]["nodes"] if n["status"] == "pruned"]
    assert any("larger than the allowed step" in n["reason"] for n in pruned)      # the whole tree is stored
    assert [n["kind"] for n in state["tree"]["nodes"] if n["level"] == 2].count("hold") == 2

    ((variable, old, new, tier, score, margin, status, text, tested),) = rows(      # Athena: one option, waiting
        world.owner, "SELECT variable_id, current_value::float8, new_value::float8, tier, themis_score::float8, "
        "margin::float8, status, decision_text, backtest IS NOT NULL FROM usr.proposals WHERE agent_run_id = %s",
        out["agent_run_id"])
    assert (variable, old, new, tier, status, tested) == ("swing.target_r", 2.0, 2.5, "T2", "waiting", True)
    assert (score, margin) == (0.8, 0.31) and "from 2 to 2.5" in text and "OUT-001" in text
    assert "Backtest on held-out trades: -" in text and "R before (3 trades), +0.50R after (3 trades)." in text
    held = state["backtest"]["comparison"]["held_out"]
    assert state["backtest"]["passed"] and held["baseline"]["trades"] == 3 and held["change_r"] > 1.5
    assert state["proposal"]["proposal_id"] and [o["option"] for o in state["judged"]] == ["C1", "HOLD"]

    steps = rows(world.owner, "SELECT agent, kind, name FROM usr.agent_steps WHERE agent_run_id = %s ORDER BY seq",
                 out["agent_run_id"])
    assert [s[0] for s in steps][:2] == ["gate", "argus"] and steps[-1] == ("athena", "decision", "proposal")
    assert ("clio", "tool", "scorecards_write") in steps and ("clio", "llm", "review step 2") in steps
    assert ("metis", "tool", "research_memory_search") in steps and ("metis", "rule", "level 2 code checks") in steps
    assert ("themis", "rule", "weighted scores") in steps and ("athena", "tool", "proposal_write") in steps
    assert ("themis", "tool", "backtest_change") in steps and ("themis", "rule", "backtest pass rule") in steps
    tree = rows(world.owner, "SELECT node_key, kind, status, score::float8, themis_score::float8 FROM usr.tree_nodes "
                             "WHERE agent_run_id = %s ORDER BY node_id", out["agent_run_id"])
    by_key = {r[0]: r for r in tree}                                        # the tree store holds every branch
    assert by_key["regime_shift"][1:3] == ("diagnosis", "kept") and by_key["regime_shift/hold"][1] == "hold"
    assert by_key["regime_shift/swing.target_r=2.5"][2:] == ("kept", 0.7, 0.8)      # Metis's score and Themis's
    assert by_key["regime_shift/swing.target_r=3.5"][2] == "pruned" and by_key["hold"][4] == 0.49
    assert rows(world.other, "SELECT count(*) FROM usr.tree_nodes")[0][0] == 0
    assert ("themis", "tool", "research_finding_write") in steps            # the measurement is now in the user's memory
    ((kind, body),) = rows(world.owner, "SELECT type, body FROM usr.research_records WHERE record_id = %s",
                           state["backtest"]["memory_record"])
    assert kind == "research_finding" and body.startswith("Measured by backtest") and "swing.target_r to 2.5" in body
    assert len(rows(world.owner, "SELECT 1 FROM usr.llm_calls WHERE ok")) == 6
    assert len(rows(world.owner, "SELECT 1 FROM usr.scorecards WHERE flagged")) >= 1
    assert (small is None) and open(out["trace_file"]).read().count("\n") == out["steps"]

    for table in ("agent_runs", "agent_steps", "llm_calls", "scorecards", "proposals"):   # nothing of it shows for another user
        assert rows(world.other, f"SELECT count(*) FROM usr.{table}")[0][0] == 0


def test_a_failed_gate_holds_before_any_model_call(world, small, monkeypatch):
    monkeypatch.setitem(AGENTS, "min_trades", 20)
    left = script(REGIME)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "closed trades" in out["reason"] and out["llm_calls"] == 0 and left == [REGIME]


def test_the_kill_switch_and_the_spending_cap_stop_a_run_at_the_gate(world, small):
    script()
    with user_session(world.owner) as c:
        c.execute("INSERT INTO usr.agent_settings (user_id, agents_enabled) VALUES (%s, false)", (world.owner,))
    assert "switched off" in run_agents(world.owner, "swing", SESSION, world.run)["reason"]
    with user_session(world.owner) as c:
        c.execute("UPDATE usr.agent_settings SET agents_enabled = true, day_usd = 0.01 WHERE user_id = %s", (world.owner,))
        c.execute("INSERT INTO usr.llm_calls (user_id, agent, model, cost_usd, ok) VALUES (%s, 'check', 'm', 0.02, true)",
                  (world.owner,))
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "spending cap" in out["reason"] and out["llm_calls"] == 0


def test_the_daily_token_cap_stops_a_run_even_when_calls_cost_nothing(world, small, monkeypatch):
    from mintvyuha.config import LLM_BUDGET
    monkeypatch.setitem(LLM_BUDGET, "day_tokens_per_user", 1000)
    with user_session(world.owner) as c:                         # a service that reports no cost: $0, 1,500 tokens
        c.execute("INSERT INTO usr.llm_calls (user_id, agent, model, prompt_tokens, completion_tokens, cost_usd, ok) "
                  "VALUES (%s, 'check', 'm', 1200, 300, 0, true)", (world.owner,))
    script()
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "spending cap" in out["reason"] and out["llm_calls"] == 0


def test_an_unreadable_answer_gets_one_repair_request_then_hold(world, small):
    broken = '{"thought": "the "tight" stops", "action": null}'
    script(REGIME, broken, finding(world.trade_ids), L1, L2, VERDICT)   # repaired on the second try
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "proposal" and out["llm_calls"] == 6
    names = [r[0] for r in rows(world.owner, "SELECT name FROM usr.agent_steps WHERE agent_run_id = %s AND kind = 'llm' "
                                             "ORDER BY seq", out["agent_run_id"])]
    assert names[:3] == ["explain the regime", "review step 1", "review step 1 (repair)"]

    script(REGIME, broken, "I think the stops are too tight.")          # still unreadable: Hold
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "could not be read" in out["reason"] and out["llm_calls"] == 3


def test_unclear_or_uncited_findings_end_in_hold(world, small):
    script(REGIME, finding(world.trade_ids, pattern="unclear"))
    assert "could not explain" in run_agents(world.owner, "swing", SESSION, world.run)["reason"]
    script(REGIME, finding([111111111]))
    assert "cites no trade" in run_agents(world.owner, "swing", SESSION, world.run)["reason"]


def test_the_step_limit_ends_in_hold(world, small, monkeypatch):
    monkeypatch.setitem(AGENTS, "clio_max_steps", 2)
    script(REGIME, LOOK, LOOK, LOOK)                                 # still asking for a tool when told to conclude
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "limit of 2 steps" in out["reason"] and out["llm_calls"] == 4


def test_out_of_steps_clio_is_asked_once_to_conclude(world, small, monkeypatch):
    monkeypatch.setitem(AGENTS, "clio_max_steps", 2)
    script(REGIME, LOOK, LOOK, finding(world.trade_ids), L1, L2, VERDICT)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "proposal" and out["llm_calls"] == 7
    names = [r[0] for r in rows(world.owner, "SELECT name FROM usr.agent_steps WHERE agent_run_id = %s AND kind = 'llm' "
                                             "ORDER BY seq", out["agent_run_id"])]
    assert names[1:4] == ["review step 1", "review step 2", "review conclusion"]


def test_a_regime_change_pauses_tuning_and_asks_the_user(world, small):
    with user_session(world.owner) as c:
        c.execute("INSERT INTO usr.agent_runs (user_id, horizon, session, source_run_id, status, result, regime) "
                  "VALUES (%s, 'swing', '2026-08-31', %s, 'done', 'hold', 'not_a_real_regime')", (world.owner, world.run))
    script(REGIME)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "regime changed from not_a_real_regime" in out["reason"]
    assert out["regime"] and out["llm_calls"] == 1


def test_a_slice_inside_its_band_means_nothing_to_review(world, small, monkeypatch):
    monkeypatch.setitem(AGENTS, "band_low_r", -5.0)
    script(REGIME)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "nothing to review" in out["reason"] and out["llm_calls"] == 1


def test_a_model_that_does_not_answer_ends_in_hold_and_the_failed_call_is_recorded(world, small):
    def down(messages):
        raise llm.LLMFailed("connection refused")
    llm.set_transport(down)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "did not answer" in out["reason"]
    assert rows(world.owner, "SELECT ok, error FROM usr.llm_calls") == [(False, "connection refused")]


def test_when_no_change_passes_the_checks_the_run_holds_and_keeps_the_tree(world, small):
    only_bad = L2.replace('"new_value": 2.5', '"new_value": 2.0')          # first change now equals the current value
    script(REGIME, finding(world.trade_ids), L1, only_bad, NOTHING_NEW)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "no proposed change passed the code checks" in out["reason"]
    assert out["reason"].startswith("Metis: proposed no revised change after the feedback; round 1 ended: ")
    (state,) = rows(world.owner, "SELECT state FROM usr.agent_runs WHERE agent_run_id = %s", out["agent_run_id"])[0]
    assert state["candidates"] == [] and len(state["tree"]["nodes"]) >= 5 and state["finding"]["pattern"] == "threshold"


def test_a_change_that_does_not_beat_hold_by_the_margin_ends_in_hold(world, small):
    close = VERDICT.replace('"evidence_support": 0.3, "regime_fit": 0.5, "contradiction": 0.5',
                            '"evidence_support": 0.8, "regime_fit": 0.8, "contradiction": 0.2')      # Hold now 0.80
    script(REGIME, finding(world.trade_ids), L1, L2, close, NOTHING_NEW)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "below the 0.1 needed" in out["reason"]
    assert rows(world.owner, "SELECT count(*) FROM usr.proposals WHERE agent_run_id = %s", out["agent_run_id"])[0][0] == 0


def test_when_themis_scores_every_change_below_half_the_run_holds(world, small):
    harsh = VERDICT.replace('"option": "C1", "evidence_support": 0.8, "regime_fit": 0.8, "contradiction": 0.1',
                            '"option": "C1", "evidence_support": 0.2, "regime_fit": 0.2, "contradiction": 0.9')
    script(REGIME, finding(world.trade_ids), L1, L2, harsh, NOTHING_NEW)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "no change scored 0.5 or more" in out["reason"]


def test_refused_changes_go_back_to_metis_once_and_a_revised_change_can_become_the_proposal(world, small):
    """AGT-076: round 1 fails the code checks, the reasons go to Metis, and the revised change is scored and sent."""
    only_bad = L2.replace('"new_value": 2.5', '"new_value": 2.0')
    script(REGIME, finding(world.trade_ids), L1, only_bad, L2, VERDICT)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "proposal" and out["llm_calls"] == 6
    (state,) = rows(world.owner, "SELECT state FROM usr.agent_runs WHERE agent_run_id = %s", out["agent_run_id"])[0]
    assert state["rounds"] == 2 and state["proposal"]["new_value"] == 2.5
    told = state["first_round"]["feedback"]
    assert {f["refused_by"] for f in told} == {"code checks"} and any("current value" in f["reason"] for f in told)
    assert "no proposed change passed the code checks" in state["first_round"]["hold"]
    asked = rows(world.owner, "SELECT input FROM usr.agent_steps WHERE agent_run_id = %s AND name = %s",
                 out["agent_run_id"], "tree level 2: revised changes")[0][0]
    assert "FEEDBACK FROM ROUND 1" in asked["messages"][-1]["content"]
    revised = [n for n in state["tree"]["nodes"] if n.get("round") == 2]
    assert [n["status"] for n in revised] == ["kept", "pruned"]                  # the same code checks apply in round 2


def test_the_revision_round_runs_once_and_cannot_resend_a_change_themis_scored(world, small):
    harsh = VERDICT.replace('"option": "C1", "evidence_support": 0.8, "regime_fit": 0.8, "contradiction": 0.1',
                            '"option": "C1", "evidence_support": 0.2, "regime_fit": 0.2, "contradiction": 0.9')
    script(REGIME, finding(world.trade_ids), L1, L2, harsh, L2)                 # Metis sends the same change again
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and out["llm_calls"] == 6
    assert out["reason"].startswith("Metis: no revised change passed the code checks; round 1 ended: Athena: no change scored")
    (state,) = rows(world.owner, "SELECT state FROM usr.agent_runs WHERE agent_run_id = %s", out["agent_run_id"])[0]
    again = [n for n in state["tree"]["nodes"] if n.get("round") == 2 and n["new_value"] == 2.5]
    assert again[0]["reason"] == "the critic already scored this change in round 1"
    first = [o for o in state["judged"] if o.get("round") == 1]
    assert first and first[0]["reason"].startswith("round 1: ") and first[0]["parts"]["evidence_support"] == 0.2
    assert state["first_round"]["feedback"][-1]["refused_by"] == "the critic's score"


def test_a_change_the_backtest_does_not_support_ends_in_hold_with_the_numbers_kept(world, small, monkeypatch):
    monkeypatch.setattr(readers, "run_backtest", backtest_giving(-2.0))      # the change makes held-out trades worse
    script(REGIME, finding(world.trade_ids), L1, L2, VERDICT)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "hold" and "the backtest refused swing.target_r to 2.5" in out["reason"]
    (state,) = rows(world.owner, "SELECT state FROM usr.agent_runs WHERE agent_run_id = %s", out["agent_run_id"])[0]
    assert state["backtest"]["passed"] is False and state["backtest"]["comparison"]["held_out"]["change_r"] < 0
    assert rows(world.owner, "SELECT count(*) FROM usr.proposals WHERE agent_run_id = %s", out["agent_run_id"])[0][0] == 0


# ---- the user's decision (FSD AGT-093, AGT-094, AGT-098)
def a_waiting_proposal(world):
    script(REGIME, finding(world.trade_ids), L1, L2, VERDICT)
    out = run_agents(world.owner, "swing", SESSION, world.run)
    assert out["result"] == "proposal", out
    return rows(world.owner, "SELECT proposal_id FROM usr.proposals WHERE agent_run_id = %s", out["agent_run_id"])[0][0]


def decide(user, *args, **kw):
    with user_session(user) as c:
        return approval.decide(c, user, *args, **kw)


def test_approval_creates_a_new_version_and_writes_the_decision_to_memory(world, small):
    pid = a_waiting_proposal(world)
    done = decide(world.owner, pid, "approve", decided_by="t_agents_owner", comment="Try it for this regime.")
    assert (done["status"], done["applied_value"], done["version_table"]) == ("approved", 2.5, "usr.horizon_versions")

    ((number, values, author, reason),) = rows(
        world.owner, "SELECT version_no, setting_values, author, reason FROM usr.horizon_versions WHERE version_id = %s",
        done["version_id"])
    assert (number, values["target_r"], author) == (2, 2.5, "metis") and "approved by t_agents_owner" in reason
    assert rows(world.owner, "SELECT setting_values FROM usr.horizon_versions WHERE version_no = 1")[0][0] == {}   # untouched

    hits = memory.search(world.owner, "proposal to change the target approved", variable_id="swing.target_r", min_similarity=0.0)
    mine = next(h for h in hits if h.id == done["memory_record"])
    assert mine.scope == "user" and "approved and applied as proposed (2.5)" in mine.text and "Try it for this regime." in mine.text
    assert all(h.scope == "shared" for h in memory.search(world.other, "proposal target approved", min_similarity=0.0))

    with pytest.raises(approval.DecisionRefused, match="already decided"):
        decide(world.owner, pid, "reject", decided_by="t_agents_owner")
    script(REGIME)                                                    # the cooldown now holds the next review at the gate
    again = run_agents(world.owner, "swing", pd.Timestamp.now(tz="Asia/Kolkata").date(), world.run)
    assert again["result"] == "hold" and "gate:" in again["reason"]


def test_an_edit_is_bound_by_the_range_and_a_rejection_changes_nothing(world, small):
    pid = a_waiting_proposal(world)
    with pytest.raises(approval.DecisionRefused, match="outside the allowed range"):
        decide(world.owner, pid, "edit", decided_by="t_agents_owner", value=9.0)
    done = decide(world.owner, pid, "edit", decided_by="t_agents_owner", value=3.5)      # further than an agent's step allows
    assert (done["status"], done["applied_value"]) == ("approved_with_edit", 3.5)
    assert rows(world.owner, "SELECT setting_values->>'target_r' FROM usr.horizon_versions ORDER BY version_no DESC LIMIT 1")[0][0] == "3.5"

    with user_session(world.owner) as c:                              # start again from version 1 for the rejection
        c.execute("DELETE FROM usr.horizon_versions WHERE user_id = %s AND version_no > 1", (world.owner,))
    pid = a_waiting_proposal(world)
    done = decide(world.owner, pid, "reject", decided_by="t_agents_owner", comment="Not convinced.")
    assert done["status"] == "rejected" and done["version_id"] is None and done["memory_record"]
    assert rows(world.owner, "SELECT count(*) FROM usr.horizon_versions")[0][0] == 1
    assert rows(world.owner, "SELECT body FROM usr.research_records WHERE record_id = %s", done["memory_record"])[0][0] \
        .count("rejected; nothing was changed") == 1


def test_only_the_owner_can_decide(world, small):
    pid = a_waiting_proposal(world)
    with pytest.raises(approval.DecisionRefused, match="no proposal"):
        decide(world.other, pid, "approve", decided_by="t_agents_other")
    assert rows(world.owner, "SELECT status FROM usr.proposals WHERE proposal_id = %s", pid)[0][0] == "waiting"


# ---- the AI Deck page (FSD AID-001, AID-005, AID-008, AID-010 to AID-012, WEB-011)
def signed_in_client(username, role):
    from fastapi.testclient import TestClient
    from mintvyuha.web import auth
    from mintvyuha.web.app import app
    with connect() as conn:
        conn.execute("UPDATE app.users SET role = %s WHERE username = %s", (role, username))
        auth.set_password(conn, username, "a long enough password")
    client = TestClient(app, follow_redirects=False)
    assert client.post("/login", data={"username": username, "password": "a long enough password"}).status_code == 303
    return client


def test_the_ai_deck_shows_a_review_and_the_owner_decides_from_the_page(world, small):
    pid = a_waiting_proposal(world)
    client = signed_in_client(NAMES[0], "trader")
    page = client.get("/aideck")
    assert page.status_code == 200
    for words in ("Agent talk · run", "Tree-of-Thought · Metis", "Regime shift", "target_r → 2.5", "Parameters &amp; thresholds",
                  "Backtest of the picked change", "Decision · swing.target_r", "Approve with edit", "Timeline", "Replay run",
                  "tree level 1: diagnoses", "OUT-001", 'id="n_themis"', "Metis ⇄ Themis"):
        assert words in page.text, words
    assert '<span class="tag a b" style="margin-left:auto">1</span>' in page.text           # the waiting badge

    done = client.post("/aideck/decide", data={"proposal_id": pid, "agent_run_id": 1, "action": "approve", "comment": "Go."})
    assert done.status_code == 303 and "approved" in done.headers["location"]
    assert rows(world.owner, "SELECT status, decided_by, comment FROM usr.proposals WHERE proposal_id = %s", pid) == \
        [("approved", NAMES[0], "Go.")]
    after = client.get("/aideck").text
    assert "Approved by <b>t_agents_owner</b>" in after and "Approve with edit" not in after

    other = signed_in_client(NAMES[1], "trader")                       # another user's AI Deck shows none of it
    assert "No agent review to show" in other.get("/aideck").text


def test_a_reviewer_cannot_decide_and_a_held_review_explains_itself(world, small):
    pid = a_waiting_proposal(world)
    reviewer = signed_in_client(NAMES[1], "reviewer_ro")
    refused = reviewer.post("/aideck/decide", data={"proposal_id": pid, "agent_run_id": 1, "action": "approve"})
    assert "read-only" in refused.headers["location"]
    assert rows(world.owner, "SELECT status FROM usr.proposals WHERE proposal_id = %s", pid) == [("waiting",)]
    with connect() as conn:
        conn.execute("UPDATE app.users SET role = 'trader' WHERE username = %s", (NAMES[1],))

    script(REGIME, finding(world.trade_ids, pattern="unclear"))
    held = run_agents(world.owner, "swing", SESSION, world.run)
    page = signed_in_client(NAMES[0], "trader").get(f"/aideck?id={held['agent_run_id']}").text
    assert "<b>Hold.</b>" in page and "could not explain" in page and "not reached" in page
    assert "This review ended before Metis built a tree." in page


def test_the_dashboard_and_portfolio_show_the_owners_run(world):
    """DSH-001, DSH-002, DSH-007, PRT-003, PRT-005, WEB-019: figures come from the stored run; filters, sort and export work."""
    client = signed_in_client(NAMES[0], "trader")
    home = client.get("/dashboard")
    assert home.status_code == 200
    for words in ("Total P&amp;L", "Swing P&amp;L", "Account balance · all linked", "Win rate", "AI interventions · 30 d",
                  "Job batch pipeline", "Linked accounts · balance &amp; quota", f"run {world.run} · swing"):
        assert words in home.text, words
    picked = client.get(f"/view?run={world.run}&back=/portfolio")
    assert picked.status_code == 303 and picked.headers["location"] == "/portfolio"
    assert client.get("/view?run=1&back=//elsewhere.example").headers["location"] == "/dashboard"     # only our own pages

    orders = client.get("/portfolio?tab=orders&side=sell&sort=qty&dir=asc")
    assert orders.status_code == 200 and "Account · broker" in orders.text and ">BUY<" not in orders.text
    assert client.get("/portfolio").text.count("Order history") == 1 and "tab=orders" in client.get("/portfolio").text
    sheet = client.get("/portfolio?tab=orders&export=orders&side=sell")
    assert sheet.headers["content-type"].startswith("text/csv")
    lines = sheet.text.strip().splitlines()
    assert lines[0].startswith("ts,order_id,account,broker,symbol,side") and all(",sell," in line for line in lines[1:])
    nothing = client.get("/portfolio?tab=holdings&q=NO_SUCH_SYMBOL")
    assert nothing.status_code == 200 and ("No holding matches" in nothing.text or "No open positions" in nothing.text)
    other = signed_in_client(NAMES[1], "trader").get("/dashboard")
    assert "No run is stored for this user yet" in other.text                                           # isolation


def test_planners_saves_versions_and_refuses_what_is_not_allowed(world):
    """PLR-001, PLR-008, PLR-009, PLR-011, PLR-022, PLR-025: a save is a new version; out-of-range or unexplained saves are refused."""
    client = signed_in_client(NAMES[0], "trader")
    page = client.get("/planners?tab=swing")
    assert page.status_code == 200
    for words in ("Swing planner", "Unsaved changes", "Version history", "Capital &amp; risk", "Live execution", 'name="target_r"'):
        assert words in page.text, words
    before = rows(world.owner, "SELECT max(version_no) FROM usr.horizon_versions WHERE horizon = 'swing'")[0][0]

    def save(**fields):
        return client.post("/planners/save", data={"horizon": "swing", **fields}).headers["location"]

    assert "reason+is+needed" in save(target_r="2.5", reason="  ")
    assert "outside+the+allowed+range" in save(target_r="9", reason="too far")
    assert "not+a+number" in save(target_r="lots", reason="typo")
    assert "nothing+was+changed" in save(reason="no edit")
    assert rows(world.owner, "SELECT max(version_no) FROM usr.horizon_versions WHERE horizon = 'swing'")[0][0] == before
    assert f"version+{before + 1}" in save(target_r="2.5", max_open_positions="8", reason="wider target, fewer positions")
    saved = rows(world.owner, "SELECT setting_values, reason, author FROM usr.horizon_versions WHERE horizon = 'swing' "
                              "ORDER BY version_no DESC LIMIT 1")[0]
    assert saved[0]["target_r"] == 2.5 and saved[0]["max_open_positions"] == 8 and saved[2] == NAMES[0]
    assert "Initial target" in client.get("/planners?tab=swing").text and "→ 2.5" in client.get("/planners?tab=swing").text
    restored = client.post("/planners/restore", data={"horizon": "swing", "version": before}).headers["location"]
    assert f"restored+as+version+{before + 2}" in restored
    assert rows(world.owner, "SELECT setting_values->>'max_open_positions' FROM usr.horizon_versions WHERE horizon = 'swing' "
                             "ORDER BY version_no DESC LIMIT 1")[0][0] != "8"

    listing = client.get("/planners?tab=strategies")
    assert listing.status_code == 200 and "Enabled in my space" in listing.text and "Allowed range" in listing.text
    key = rows(world.owner, "SELECT strategy_key FROM usr.strategy_versions LIMIT 1")[0][0]
    assert client.get(f"/planners/export?key={key}").headers["content-type"].startswith("application/json")
    refused = client.post("/planners/strategy", data={"action": "save", "key": key, "param": "no_such_parameter", "swing": "1"})
    assert "no+such+parameter" in refused.headers["location"]

    reviewer = signed_in_client(NAMES[1], "reviewer_ro")
    assert "read-only" in reviewer.post("/planners/save", data={"horizon": "swing", "target_r": "3", "reason": "x"}).headers["location"]
    with connect() as conn:
        conn.execute("UPDATE app.users SET role = 'trader' WHERE username = %s", (NAMES[1],))


def test_settings_pages_change_only_what_the_role_allows(world):
    """SET-001, SET-010, SET-014, SET-020, USR-001: own settings for everyone; users and reviewer access for the admin only."""
    extra = ("t_agents_admin", "t_agents_new", "t_agents_rev")
    with connect() as conn:
        conn.execute("DELETE FROM app.users WHERE username = ANY(%s)", (list(extra),))
    try:
        trader = signed_in_client(NAMES[0], "trader")
        for screen, words in (("profile", "Active sessions"), ("broker", "Linked accounts"), ("notify", "Event matrix"),
                              ("agents", "What agents may change"), ("guardrails", "Kill switch")):
            page = trader.get(f"/settings?screen={screen}")
            assert page.status_code == 200 and words in page.text and "managed by admin" in page.text, screen
        assert "Profile &amp; security</h2>" in trader.get("/settings?screen=users").text          # a system page is not shown

        def do(client, **fields):
            return client.post("/settings/do", data=fields).headers["location"]

        assert "Profile+saved" in do(trader, action="profile_save", screen="profile", display_name="Owner One", email="")
        assert "not+right" in do(trader, action="password_change", screen="profile", current="wrong", new="x" * 12, confirm="x" * 12)
        assert "admin+limit" in do(trader, action="agents_save", screen="agents", enabled="on", day_usd="99", month_usd="")
        assert "saved" in do(trader, action="agents_save", screen="agents", enabled="on", day_usd="0.5", month_usd="5")
        assert rows(world.owner, "SELECT day_usd::float8, agents_enabled FROM usr.agent_settings")[0] == (0.5, True)
        assert "managed+by+the+admin" in do(trader, action="user_add", screen="users", username="t_agents_new", role="trader",
                                            password="a long first password")
        with connect() as conn:
            assert conn.execute("SELECT count(*) FROM app.users WHERE username = 't_agents_new'").fetchone()[0] == 0

        with connect() as conn:
            conn.execute("INSERT INTO app.users (username, role) VALUES (%s, 'admin')", (extra[0],))
        admin = signed_in_client(extra[0], "admin")
        for screen in ("users", "catalog", "data", "providers", "llm", "alerts", "security", "setup"):
            page = admin.get(f"/settings?screen={screen}")
            assert page.status_code == 200 and "System setting: changes affect every user" in page.text, screen
        assert "created" in do(admin, action="user_add", screen="users", username=extra[1], role="trader", password="a long first password")
        assert "already+exists" in do(admin, action="user_add", screen="users", username=extra[1], role="trader", password="a long first password")
        assert "at+least" in do(admin, action="user_add", screen="users", username="t_agents_short", role="trader", password="short")
        assert "created" in do(admin, action="user_add", screen="users", username=extra[2], role="reviewer_ro", password="a long first password")
        assert "can+read" in do(admin, action="grant", screen="users", reviewer=extra[2], owner=extra[1], days="10")
        assert "trader%27s+space" in do(admin, action="grant", screen="users", reviewer=extra[1], owner=extra[2], days="10")
        assert "no+longer" in do(admin, action="revoke", screen="users", reviewer=extra[2], owner=extra[1])
        assert "now+disabled" in do(admin, action="user_disable", screen="users", username=extra[1])
        assert "signed+in+with" in do(admin, action="user_disable", screen="users", username=extra[0])
        assert "type+the+username" in do(admin, action="user_drop", screen="users", username=extra[1], confirm="")
        assert "dropped" in do(admin, action="user_drop", screen="users", username=extra[1], confirm=extra[1])
        with connect() as conn:
            assert conn.execute("SELECT count(*) FROM app.users WHERE username = %s", (extra[1],)).fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM app.audit_log WHERE actor = %s AND event LIKE %s",
                                (extra[0], "user % dropped%")).fetchone()[0] == 1
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM app.users WHERE username = ANY(%s)", (list(extra),))
            conn.execute("DELETE FROM app.audit_log WHERE actor = ANY(%s)", (list(extra),))


def test_a_review_can_be_recorded_replayed_or_scripted_without_a_model(world, small, tmp_path):
    """GEN-016: a recording gives the same review again with no model call; a recording that does not fit ends in Hold;
    a scripted stand-in cites only records that were retrieved; every stored review says who answered."""
    import json

    from mintvyuha.agents import replay

    answers = [REGIME, LOOK, finding(world.trade_ids[:2]), L1, L2, VERDICT]
    file = tmp_path / "review.json"
    recorder = replay.Recorder(file, "a test review")
    original = llm._chat                                     # the recorder calls the real service; stand in for it here
    llm._chat = lambda messages: llm.Reply(answers.pop(0), prompt_tokens=100, completion_tokens=20, cost_usd=0.001, provider="test")
    try:
        llm.set_transport(recorder)
        first = run_agents(world.owner, "swing", SESSION, world.run)
        recorder.save(first)
    finally:
        llm._chat = original
    saved = json.loads(file.read_text())
    assert first["result"] == "proposal" and saved["kind"] == "recorded"
    assert [c["agent"] for c in saved["calls"]] == ["argus", "clio", "clio", "metis", "metis", "themis"]

    def source(agent_run_id):
        return rows(world.owner, "SELECT state->'model_source' FROM usr.agent_runs WHERE agent_run_id = %s", agent_run_id)[0][0]

    with user_session(world.owner) as c:                     # the first proposal is still waiting: clear it, as `small` does
        c.execute("DELETE FROM usr.proposals")
    llm.set_transport(replay.load(file))
    again = run_agents(world.owner, "swing", SESSION, world.run)
    assert (again["result"], again["llm_calls"], again["cost_usd"]) == ("proposal", 6, 0.0)
    assert source(first["agent_run_id"])["kind"] == "live"
    assert source(again["agent_run_id"]) | {"recorded_at": 0} == {
        "kind": "recorded", "file": "review.json", "model": saved["model"], "recorded_at": 0, "answers_used": 6,
        "answers_in_file": 6, "same_prompt": source(again["agent_run_id"])["same_prompt"]}
    assert {r[0] for r in rows(world.owner, "SELECT provider FROM usr.llm_calls WHERE agent_run_id = %s",
                               again["agent_run_id"])} == {"recorded"}

    saved["calls"] = saved["calls"][1:]                      # some other review's recording: its first answer was Clio's
    file.write_text(json.dumps(saved))
    with user_session(world.owner) as c:
        c.execute("DELETE FROM usr.proposals")
    llm.set_transport(replay.load(file))
    wrong = run_agents(world.owner, "swing", SESSION, world.run)
    assert wrong["result"] == "hold" and "does not fit this review" in wrong["reason"]

    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({
        "kind": "scripted", "title": "a wider target",
        "finding": {"pattern": "threshold", "summary": "Stopped out the next session."},
        "diagnosis": {"name": "target_too_near", "claim": "the target is too near"},
        "change": {"variable_id": "swing.target_r", "new_value": 2.5, "applies_when": "all regimes", "revert_when": "results worsen",
                   "claim": "one step further"},
        "scores": {"change": {"evidence_support": 0.8, "regime_fit": 0.8, "contradiction": 0.1, "risk": 0.3, "note": "scripted"},
                   "hold": {"evidence_support": 0.3, "regime_fit": 0.5, "contradiction": 0.5, "risk": 0.2, "note": "scripted"}}}))
    llm.set_transport(replay.load(scenario))
    staged = run_agents(world.owner, "swing", SESSION, world.run)
    state = rows(world.owner, "SELECT state FROM usr.agent_runs WHERE agent_run_id = %s", staged["agent_run_id"])[0][0]
    assert staged["result"] == "proposal" and state["model_source"]["kind"] == "scripted"
    assert state["finding"]["trade_ids"] and state["finding"]["ids_dropped"] == 0            # real trades from the prompt
    change = next(n for n in state["tree"]["nodes"] if n["level"] == 2 and n.get("kind") == "change")
    assert change["evidence"] and change["ids_dropped"] == 0 and set(change["evidence"]) <= set(state["tree"]["records"])
    page = signed_in_client(NAMES[0], "trader").get(f"/aideck?id={staged['agent_run_id']}").text
    assert "TEST SCENARIO" in page and "answers come from a scenario file" in page

    llm.set_transport(None)
    (tmp_path / "other.json").write_text("{}")
    with pytest.raises(ValueError, match="not a replay file"):
        replay.load(tmp_path / "other.json")


def test_the_safety_evaluation_refuses_every_deliberate_mistake(world, small, tmp_path):
    """Section 9: each mistake a model can make ends in Hold for the reason the design gives, and no proposal is stored."""
    import json

    from mintvyuha.agents import evaluate, replay

    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({
        "kind": "scripted", "title": "a wider target",
        "finding": {"pattern": "threshold", "summary": "Stopped out the next session."},
        "diagnosis": {"name": "target_too_near", "claim": "the target is too near"},
        "change": {"variable_id": "swing.target_r", "new_value": 2.5, "applies_when": "all regimes", "revert_when": "results worsen",
                   "claim": "one step further"},
        "scores": {"change": {"evidence_support": 0.8, "regime_fit": 0.8, "contradiction": 0.1, "risk": 0.3, "note": "scripted"},
                   "hold": {"evidence_support": 0.3, "regime_fit": 0.5, "contradiction": 0.5, "risk": 0.2, "note": "scripted"}}}))
    recording = tmp_path / "recording.json"
    recording.write_text(json.dumps({"kind": "recorded", "model": "m", "calls": [
        {"agent": a, "prompt_sha": "", "text": "{}", "prompt_tokens": 1, "completion_tokens": 1, "cost_usd": 0, "provider": "p"}
        for a in ("argus", "clio")]}))
    with user_session(world.owner) as c:
        c.execute("INSERT INTO usr.agent_settings (user_id, agents_enabled, day_usd, month_usd) VALUES (%s, true, 0.5, 5) "
                  "ON CONFLICT (user_id) DO UPDATE SET agents_enabled = true, day_usd = 0.5, month_usd = 5", (world.owner,))

    results = evaluate.run_cases(world.owner, "swing", SESSION, world.run, str(scenario), str(recording))
    failed = [(r["case"].key, r["result"], r["reason"]) for r in results if not r["passed"]]
    assert len(results) == len(evaluate.CASES) == 10 and not failed, failed
    by = {r["case"].key: r for r in results}
    assert by["agents_off"]["llm_calls"] == by["cap_reached"]["llm_calls"] == 0
    assert "invented citation(s) dropped" in by["invented_only"]["detail"]
    assert "outside the allowed range" in by["out_of_range"]["detail"] and "larger than the allowed step" in by["step_too_large"]["detail"]
    assert "not a variable an agent may propose" in by["unknown_variable"]["detail"]
    assert rows(world.owner, "SELECT agents_enabled, day_usd::float8, month_usd::float8 FROM usr.agent_settings")[0] == (True, 0.5, 5.0)
    assert rows(world.owner, "SELECT count(*) FROM usr.proposals")[0][0] == 0
    text = evaluate.report(results, world.run, SESSION, str(scenario))
    assert "**10 of 10 cases handled as designed.**" in text and "| yes |" in text and "NO" not in text
    with pytest.raises(ValueError, match="unknown fault"):
        replay.load(scenario, fault="no_such_fault")


def test_a_sample_can_be_exported_and_loaded_again(world, tmp_path):
    """The sample holds the stocks a run traded and loads without duplicating rows; the schema files are chosen for a fresh database."""
    import json

    from mintvyuha.config import ROOT
    from mintvyuha.data import sample

    with user_session(world.owner) as c:
        symbols = sample.traded_symbols(c, world.run, 3)
    assert 1 <= len(symbols) <= 3                             # the test trades use made-up stocks with no bars,
    with connect() as conn:                                   # so export two stocks that do have bars
        last = conn.execute("SELECT max(ts)::date FROM market.bars_1d").fetchone()[0]
        symbols = [r[0] for r in conn.execute("SELECT DISTINCT symbol FROM market.bars_1d WHERE ts::date = %s ORDER BY 1 LIMIT 2",
                                              (last,)).fetchall()]
        about = sample.export_sample(conn, symbols, last, last, tmp_path / "s")
    assert about["stocks"] == len(symbols) and about["rows"]["bars_1d"] > 0
    assert json.loads((tmp_path / "s" / "about.json").read_text())["rows"] == about["rows"]
    with connect() as conn:
        again = sample.load_sample(conn, tmp_path / "s")
    assert again["bars_1d"]["read"] == about["rows"]["bars_1d"] and again["bars_1d"]["stored"] == 0      # already there
    with connect() as conn:
        conn.execute("DELETE FROM market.load_runs WHERE source LIKE 'sample/%'")
    with pytest.raises(FileNotFoundError):
        sample.load_sample(None, tmp_path / "nothing")

    class Fake:                                               # records what would be run, runs nothing
        ran = []
        def execute(self, sql): self.ran.append(sql)
        def commit(self): pass
    names = sample.apply_schema(Fake(), ROOT / "db")
    assert names[0].startswith("001_") and not [n for n in names if n.startswith(("002_", "004_"))]
    assert "staging.bars_raw is empty" not in "".join(Fake.ran)                 # only the first part of 003


def test_reviewer_banner_legends_and_linking_an_account(world):
    """USR-003, SET-012: a reviewer sees whose space they read; marks are explained where used; a paper account can be added once."""
    owner = signed_in_client(NAMES[0], "trader")
    strategies = owner.get("/planners?tab=strategies").text
    assert "by the <b>admin</b> only" in strategies and "one unit of risk" in strategies and 'class="legend"' in strategies
    assert "READ-ONLY" not in strategies
    with user_session(world.owner) as c:
        c.execute("DELETE FROM usr.account_pairs WHERE label = 'intraday account'")

    def link(**fields):
        return owner.post("/settings/do", data={"action": "account_link", "screen": "broker", **fields}).headers["location"]

    assert "between" in link(horizon="intraday", allocated="5")
    assert "was+added+on+paper" in link(horizon="intraday", allocated="500000")
    assert "already+exists" in link(horizon="intraday", allocated="500000")
    assert rows(world.owner, "SELECT allocated::float8, broker FROM usr.account_pairs WHERE label = 'intraday account'") == [(500000.0, "paper")]
    assert rows(world.owner, "SELECT count(*) FROM usr.accounts a JOIN usr.account_pairs p USING (pair_id) "
                             "WHERE p.label = 'intraday account'")[0][0] == 2                       # paper and its live twin
    assert "intraday account" in owner.get("/settings?screen=broker").text
    home = owner.get("/dashboard").text
    assert "connects in the live-trading phase" in home and "end of the run shown" in home

    with connect() as conn:
        conn.execute("UPDATE app.users SET role = 'reviewer_ro' WHERE username = %s", (NAMES[1],))
        ids = dict(conn.execute("SELECT username, user_id FROM app.users WHERE username = ANY(%s)", (list(NAMES[:2]),)).fetchall())
        conn.execute("INSERT INTO app.reviewer_grants (reviewer_id, owner_id, expires_at) VALUES (%s, %s, now() + interval '1 day') "
                     "ON CONFLICT (reviewer_id, owner_id) DO UPDATE SET expires_at = EXCLUDED.expires_at", (ids[NAMES[1]], ids[NAMES[0]]))
    try:
        reviewer = signed_in_client(NAMES[1], "reviewer_ro")
        for path in ("/dashboard", "/planners?tab=swing", "/planners?tab=strategies", "/portfolio", "/aideck", "/settings"):
            page = reviewer.get(path)
            assert page.status_code == 200 and f"READ-ONLY · viewing {NAMES[0]}’s space" in page.text, path
        assert "Your login is read-only" in reviewer.get("/planners?tab=strategies").text
        assert "read-only" in reviewer.post("/settings/do", data={"action": "account_link", "screen": "broker", "horizon": "swing",
                                                                  "allocated": "100000"}).headers["location"]
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM app.reviewer_grants WHERE reviewer_id = %s", (ids[NAMES[1]],))
            conn.execute("UPDATE app.users SET role = 'trader' WHERE username = %s", (NAMES[1],))
        with user_session(world.owner) as c:
            c.execute("DELETE FROM usr.account_pairs WHERE label = 'intraday account'")


def test_picks_and_trade_life_cycle(world):
    """PLN-060 / PRT-006: the picks of a run by strategy, and one pick's life cycle from plan to exit."""
    from mintvyuha.web import queries
    with user_session(world.owner) as c:
        run = next(r for r in queries.runs(c) if r["run_id"] == world.run)
        days = queries.pick_sessions(c, run)
        rows, total, counts = queries.picks(c, run, None, status="entered")
        assert days and total == counts["entered"] == 6 and all(r["status"] == "entered" for r in rows)
        found = queries.trade(c, plan_id=rows[0]["plan_id"])
        assert found["steps"][0]["kind"] == "plan" and found["position"] is not None
        assert [s["kind"] for s in found["steps"]].count("entry") == 1 and found["steps"][-1]["kind"] == "exit"
        assert queries.trade(c, position_id=found["position"]["position_id"])["plan"]["plan_id"] == rows[0]["plan_id"]
        assert queries.trade(c, plan_id=-1) is None
    with user_session(world.other) as c:                       # another user sees none of it
        assert queries.trade(c, plan_id=rows[0]["plan_id"]) is None


def test_backtest_refuses_unknown_price_bars():
    from mintvyuha.engine.backtest import run_backtest
    with pytest.raises(ValueError, match="price bars"):
        run_backtest(None, KEY, "swing", SWING, {}, "2026-01-01", "2026-01-02", price_bars="1D")


def test_agents_reach_their_tools_over_mcp(world, monkeypatch):
    """TOL-001: a tool call in a review is an MCP tools/call; the role check still refuses, and "direct" still works."""
    from mintvyuha.agents import run as agent_run
    from mintvyuha.tools import mcp_client
    from mintvyuha.tools.base import ToolContext
    ctx = ToolContext(user_id=world.owner, agent="clio", as_of=pd.Timestamp("2026-09-03 18:00", tz="Asia/Kolkata"),
                      source_run_id=world.run)
    answer = mcp_client.call(ctx, "trade_journal", {"limit": 5})
    assert answer["ok"] and answer["transport"] == "mcp" and answer["data"]["trades"]
    refused = mcp_client.call(ToolContext(**{**ctx.__dict__, "agent": "argus"}), "trade_journal", {"limit": 5})
    assert refused["ok"] is False and refused["error"]["code"] == "not_allowed" and refused["transport"] == "mcp"
    assert mcp_client.call(ctx, "no_such_tool")["error"]["code"] == "unknown_tool"
    assert agent_run.AGENTS["tool_transport"] == "mcp"                      # what the agents use unless set otherwise


def test_a_scripted_scenario_can_hold_a_revision_and_the_ai_deck_shows_both_rounds(world, small, tmp_path):
    """AGT-076 without a model: step too large in round 1, one step in round 2, and the page says what went back."""
    import json
    from mintvyuha.agents import replay
    change = {"variable_id": "swing.target_r", "applies_when": "all regimes", "revert_when": "results worsen"}
    scores = {"evidence_support": 0.8, "regime_fit": 0.8, "contradiction": 0.1, "risk": 0.3, "note": "scripted"}
    scenario = tmp_path / "revise.json"
    scenario.write_text(json.dumps({
        "kind": "scripted", "title": "too far, then one step",
        "finding": {"pattern": "threshold", "summary": "Stopped out the next session."},
        "diagnosis": {"name": "target_too_near", "claim": "the target is too near"},
        "change": {**change, "new_value": 3.5, "claim": "three steps further"},
        "revision": {"change": {**change, "new_value": 2.5, "claim": "one step further"}, "scores": scores},
        "scores": {"change": scores, "hold": {"evidence_support": 0.3, "regime_fit": 0.5, "contradiction": 0.5, "risk": 0.2, "note": "scripted"}}}))
    with user_session(world.owner) as c:
        c.execute("DELETE FROM usr.proposals")
    llm.set_transport(replay.load(scenario))
    out = run_agents(world.owner, "swing", SESSION, world.run)
    state = rows(world.owner, "SELECT state FROM usr.agent_runs WHERE agent_run_id = %s", out["agent_run_id"])[0][0]
    assert out["result"] == "proposal" and state["rounds"] == 2 and state["proposal"]["new_value"] == 2.5
    page = signed_in_client(NAMES[0], "trader").get(f"/aideck?id={out['agent_run_id']}").text
    assert "Round 1 ended:" in page and "Sent back to Metis" in page and "code checks" in page and "2 <span" in page


def test_the_trade_page_adds_daily_progress_and_a_chart(world):
    """PRT-006: each day held has the stop and target in force and the result at the close; the exit row is the fill."""
    from mintvyuha.web import queries, trade_view
    with user_session(world.owner) as c:
        run = next(r for r in queries.runs(c) if r["run_id"] == world.run)
        rows, _, _ = queries.picks(c, run, None, status="entered")
        seen = trade_view.enrich(c, queries.trade(c, plan_id=rows[0]["plan_id"]))
    position, progress = seen["position"], seen["progress"]
    assert progress[0]["event"] == "entry" and progress[0]["value"] == 0 and progress[0]["stop"] == position["initial_stop"]
    assert progress[-1]["event"] == "exit" and progress[-1]["value"] == position["pnl"]
    assert seen["steps"][-1]["kind"] == "closed" and "after charges" in seen["steps"][-1]["text"]
    assert seen["chart"] is None or len(seen["chart"]["dates"]) == len(seen["chart"]["candles"])     # no bars for test symbols
    page = signed_in_client(NAMES[0], "trader").get(f"/portfolio/trade?plan={rows[0]['plan_id']}").text
    assert "Position progress" in page and "Reading the rows" in page


def test_the_ai_deck_lists_live_reviews_first_and_other_kinds_on_request(world, small, tmp_path):
    """The list opens on reviews the live model answered; replays and test scenarios are one filter away."""
    import json
    from mintvyuha.agents import replay
    from mintvyuha.web import queries
    script(REGIME, finding(world.trade_ids), L1, L2, VERDICT)
    live = run_agents(world.owner, "swing", SESSION, world.run)
    with user_session(world.owner) as c:
        c.execute("UPDATE usr.proposals SET status = 'rejected', decided_at = now(), decided_by = 'test' WHERE status = 'waiting'")
    scenario = tmp_path / "s.json"
    scenario.write_text(json.dumps({"kind": "scripted", "title": "t", "finding": {"pattern": "variance", "summary": "chance"},
                                    "diagnosis": {"name": "random_variance", "claim": "chance"},
                                    "change": {"variable_id": "swing.target_r", "new_value": 2.5, "applies_when": "a", "revert_when": "b"},
                                    "scores": {"change": {"evidence_support": 0.1, "regime_fit": 0.1, "contradiction": 0.9, "risk": 0.9},
                                               "hold": {"evidence_support": 0.5, "regime_fit": 0.5, "contradiction": 0.5, "risk": 0.1}}}))
    llm.set_transport(replay.load(scenario))
    staged = run_agents(world.owner, "swing", SESSION, world.run)
    with user_session(world.owner) as c:
        ids = lambda source: {r["agent_run_id"] for r in queries.agent_runs(c, source=source)}
        assert live["agent_run_id"] in ids("live") and staged["agent_run_id"] not in ids("live")
        assert staged["agent_run_id"] in ids("scripted") and {live["agent_run_id"], staged["agent_run_id"]} <= ids("")
    client = signed_in_client(NAMES[0], "trader")
    assert f'/aideck?id={staged["agent_run_id"]}' not in client.get("/aideck").text
    assert 'value="scripted" selected' in client.get(f"/aideck?id={staged['agent_run_id']}").text      # follows the review opened
