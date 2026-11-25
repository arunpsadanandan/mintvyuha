"""Planning (FSD PLN-051 to PLN-059). Setups here are hand-made; no strategy is involved."""
import pandas as pd
import pytest

from mintvyuha.engine.planner import build_plans, in_universe, round_to_tick
from mintvyuha.engine.settings import SWING, settings_from
from mintvyuha.strategies.base import Setup


def setup(symbol, entry=100.0, stop=98.0, score=8.0, direction="long", keys=(1.0,)):
    return Setup("any_strategy", "1", symbol, "swing", "1D", direction, entry, stop, score, None,
                 None, keys, (), {})


def plan_for(setups, **kw):
    kw.setdefault("cash_available", SWING.capital)
    return build_plans(setups, kw.pop("settings", SWING), **kw)


def test_quantity_is_capital_risk_divided_by_1r():
    (p,), _ = plan_for([setup("A")])                      # risk 1% of 10,00,000 = 10,000; 1R = 2.00
    assert p.risk_per_share == pytest.approx(2.0)
    # by risk: 10,000 / 2 = 5,000 shares, but that is 5,00,000 of stock; the 20% position cap allows 2,000
    assert p.qty == 2000
    assert p.target == pytest.approx(104.0)               # entry + 2R


def test_risk_limit_applies_when_the_stop_is_wide():
    (p,), _ = plan_for([setup("A", entry=100.0, stop=90.0)])
    assert p.qty == 1000                                   # 10,000 / 10


def test_short_target_is_below_entry():
    (p,), _ = plan_for([setup("A", entry=100.0, stop=102.0, direction="short")],
                       settings=settings_from("swing", {"direction": "both"}))
    assert p.target == pytest.approx(96.0)


def test_swing_is_long_only_by_default():
    plans, funnel = plan_for([setup("A"), setup("B", stop=102.0, direction="short")])
    assert [p.symbol for p in plans] == ["A"]
    assert ("B", "direction not traded") in funnel["dropped"]


def test_ranking_is_score_then_the_strategys_tie_breakers():
    plans, _ = plan_for([setup("LOW", score=7), setup("TIE_B", score=9, keys=(1.0,)),
                         setup("TIE_A", score=9, keys=(2.0,))])
    assert [(p.rank, p.symbol) for p in plans] == [(1, "TIE_A"), (2, "TIE_B"), (3, "LOW")]


def test_one_plan_per_symbol_and_none_for_a_symbol_already_held():
    plans, funnel = plan_for([setup("A", score=9), setup("A", score=7), setup("HELD")],
                             open_symbols=frozenset({"HELD"}))
    assert [(p.symbol, p.score) for p in plans] == [("A", 9)]
    assert funnel["one per symbol"] == 1


def test_limits_stop_the_plan_list():
    many = [setup(f"S{i}", score=9 - i * 0.1) for i in range(8)]
    plans, funnel = plan_for(many)
    assert len(plans) == SWING.max_new_plans == 5          # daily plan limit
    plans, _ = plan_for(many, open_count=8)
    assert len(plans) == 2                                 # only 2 of 10 position slots are free
    plans, funnel = plan_for(many, cash_available=450_000)
    assert len(plans) == 2                                 # each plan needs 2,00,000 of cash
    assert ("S2", "not enough cash") in funnel["dropped"]


def test_funnel_counts_every_step():
    _, funnel = plan_for([setup("A"), setup("A"), setup("B", stop=102.0, direction="short"),
                          setup("C", score=5)], settings=settings_from("swing", {"min_score": 7}))
    assert {k: funnel[k] for k in ("setups", "direction", "score", "one per symbol", "sized", "planned")} == \
        {"setups": 4, "direction": 3, "score": 2, "one per symbol": 1, "sized": 1, "planned": 1}


def test_universe_filter_and_tick_rounding():
    days = pd.DataFrame({"close": [100.0] * 20, "volume": [600_000] * 20})     # 6 crore a day
    assert in_universe(days, SWING)
    assert not in_universe(days.assign(volume=400_000), SWING)                  # 4 crore: too thin
    assert not in_universe(days.assign(close=40.0, volume=2_000_000), SWING)    # below the price floor
    assert round_to_tick(97.4712, 0.05) == 97.45
    with pytest.raises(ValueError, match="unknown horizon setting"):
        settings_from("swing", {"not_a_setting": 1})
