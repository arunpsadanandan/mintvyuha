"""The agents' coded rules: gate, regime, scorecards and answer parsing (FSD AGT-030, AGT-040, AGT-050, AGT-051).

No database and no model: these are the parts that decide, and they are plain code.
"""
import pytest
from pydantic import ValidationError

from mintvyuha.agents import llm
from mintvyuha.agents.argus import REGIMES, classify
from mintvyuha.agents.clio import Step, build_scorecards, in_slice, worst_flagged
from mintvyuha.agents.gate import GateFacts, check

GOOD = GateFacts(agents_enabled=True, budget_ok=True, stocks_today=2000, stocks_before=2010, closed_trades=40,
                 sessions_traded=30, days_since_change=None)


def facts(**change):
    return GateFacts(**{**GOOD.__dict__, **change})


# ---- gate
def test_gate_passes_when_every_check_is_met():
    assert check(GOOD) == []
    assert check(facts(days_since_change=30)) == []


@pytest.mark.parametrize("change, word", [
    ({"agents_enabled": False}, "switched off"),
    ({"budget_ok": False}, "spending cap"),
    ({"stocks_today": 1500}, "not complete"),
    ({"stocks_today": 0, "stocks_before": 0}, "not complete"),
    ({"closed_trades": 5}, "closed trades"),
    ({"sessions_traded": 3}, "sessions traded"),
    ({"days_since_change": 2}, "cooldown"),
])
def test_gate_names_each_reason_it_refuses(change, word):
    reasons = check(facts(**change))
    assert len(reasons) == 1 and word in reasons[0]


def test_gate_reports_every_failed_check_together():
    assert len(check(facts(budget_ok=False, closed_trades=0, sessions_traded=0))) == 3


# ---- regime
def index(moves):
    level, days = 100.0, []
    for m in moves:
        level *= 1 + m / 100
        days.append({"day": len(days), "move_pct": m, "level": level, "stocks": 2000})
    return days


def test_regime_rules():
    quiet = [0.05, -0.05] * 40
    assert classify(index(quiet))[0] == "sideways"
    assert classify(index(quiet[:-25] + [0.4] * 25))[0] == "trend_up"
    assert classify(index(quiet[:-25] + [-0.4] * 25))[0] == "trend_down"
    assert classify(index(quiet[:-10] + [1.5, -1.5] * 5))[0] == "high_volatility"
    assert classify(index(quiet[:-1] + [-3.5]))[0] == "crash_window"                 # one very bad day
    assert classify(index(quiet[:-5] + [-1.6] * 5))[0] == "crash_window"             # five bad days in a row
    label, measures = classify(index(quiet))
    assert label in REGIMES and {"move_20d_pct", "vol_10d", "sma_20"} <= measures.keys()


# ---- scorecards
def trade(i, r, window="open", status="closed", side="long"):
    return {"position_id": i, "strategy_key": "any_strategy", "timeframe": "1D", "direction": side,
            "time_window": window, "status": status, "pnl": r * 1000 if r is not None else None, "pnl_r": r}


def test_scorecards_per_slice_with_drift_flags():
    trades = [trade(i, -1.0) for i in range(10)] + [trade(10 + i, 2.0, "mid") for i in range(2)] + [trade(99, None, status="open")]
    cards = {c["time_window"]: c for c in build_scorecards(trades, fault_ids=set())}
    assert set(cards) == {"all_day", "open", "mid"}
    assert (cards["all_day"]["trades"], cards["all_day"]["wins"], cards["all_day"]["expectancy_r"]) == (12, 2, -0.5)
    assert cards["open"]["flagged"] and "below the band" in cards["open"]["flag_reason"]
    assert not cards["mid"]["flagged"]                               # two trades: too few to flag, whatever the result
    assert worst_flagged(list(cards.values()))["time_window"] == "open"


def test_data_fault_trades_are_left_out_before_anything_is_judged():
    trades = [trade(i, -1.0) for i in range(10)] + [trade(50, -30.0)]
    with_fault = build_scorecards(trades, fault_ids=set())[0]
    without = build_scorecards(trades, fault_ids={50})[0]
    assert with_fault["trades"] == 11 and without["trades"] == 10 and without["expectancy_r"] == -1.0


def test_a_slice_doing_better_than_its_band_is_flagged_but_not_sent_for_review():
    cards = build_scorecards([trade(i, 1.0) for i in range(12)], set())
    assert cards[0]["flagged"] and "above the band" in cards[0]["flag_reason"]
    assert worst_flagged(cards) is None
    assert worst_flagged(build_scorecards([trade(1, -1.0)], set())) is None


def test_in_slice_matches_the_scorecards_own_trades():
    card = {"strategy_key": "any_strategy", "timeframe": "1D", "side": "long", "time_window": "open"}
    assert in_slice(trade(1, -1.0), card) and not in_slice(trade(2, -1.0, "mid"), card)
    assert not in_slice(trade(3, None, status="open"), card) and not in_slice(trade(4, -1.0, side="short"), card)
    assert in_slice(trade(2, -1.0, "mid"), {**card, "time_window": "all_day"})


# ---- reading a model's answer
def test_json_is_found_inside_a_wordy_answer():
    assert llm.json_from('Sure:\n```json\n{"a": {"b": 1}}\n```') == {"a": {"b": 1}}
    with pytest.raises(ValueError):
        llm.json_from("I cannot answer that.")


def test_an_answer_that_breaks_the_schema_is_refused():
    assert Step(thought="x", action={"tool": "trade_journal"}).action.args == {}
    with pytest.raises(ValidationError):
        Step(thought="x", finding={"pattern": "a hunch", "summary": "s"})


def test_a_long_answer_is_shortened_not_refused():
    step = Step(thought="x" * 5000, finding={"pattern": "threshold", "summary": "y" * 5000,
                                             "evidence": [str(i) for i in range(20)], "trade_ids": [1]})
    assert len(step.thought) == 1200 and len(step.finding.summary) == 1200 and len(step.finding.evidence) == 8


def test_a_label_with_extra_words_is_read_as_its_label_and_an_unknown_one_is_refused():
    read = lambda p: Step(thought="x", finding={"pattern": p, "summary": "s", "trade_ids": [1]}).finding.pattern
    assert read("threshold: stop distance too tight") == "threshold" and read("Market Event") == "market_event"
    with pytest.raises(ValidationError):
        read("probably the stops")


# ---- the model service is a setting
def test_openrouter_extras_are_sent_only_to_openrouter(monkeypatch):
    from mintvyuha.config import LLM
    assert llm.uses_openrouter() and "provider" in llm.request_extras()
    monkeypatch.setitem(LLM, "base_url", "https://api.example.com/v1")
    assert not llm.uses_openrouter() and llm.request_extras() == {}


def test_cost_comes_from_the_service_or_from_prices_or_is_zero(monkeypatch):
    from mintvyuha.config import LLM
    assert llm.call_cost(0.0123, 1000, 1000) == 0.0123                   # the service's own figure wins
    assert llm.call_cost(None, 2_000, 1_000) == 0.0                      # no figure, no prices: the token cap protects
    monkeypatch.setitem(LLM, "price_in_per_million", 1.0)
    monkeypatch.setitem(LLM, "price_out_per_million", 5.0)
    assert llm.call_cost(None, 2_000, 1_000) == pytest.approx(0.007)     # 2,000 x $1 + 1,000 x $5, per million


def test_only_the_key_is_required_whatever_the_service(monkeypatch):
    from mintvyuha.config import LLM
    monkeypatch.setattr(llm, "LLM_API_KEY", "test-key")
    monkeypatch.setitem(LLM, "base_url", "https://api.example.com/v1")
    llm.check_setup()                                                    # no prices set: still allowed
    monkeypatch.setattr(llm, "LLM_API_KEY", "")
    with pytest.raises(llm.LLMFailed, match="LLM_API_KEY"):
        llm.check_setup()


def test_a_trailed_stop_is_told_apart_from_the_initial_stop():
    from mintvyuha.tools.readers import exit_kind
    base = {"exit_reason": "stop", "initial_stop": 98.0, "final_stop": 98.0}
    assert exit_kind(base) == "initial_stop" and exit_kind({**base, "final_stop": 99.5}) == "trailed_stop"
    assert exit_kind({**base, "exit_reason": "target"}) == "target" and exit_kind({**base, "exit_reason": None}) is None
