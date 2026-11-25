"""The strategy contract and registry (FSD STF-004 to STF-007, STF-010 to STF-019).

Everything here uses a dummy strategy defined in this file, so it proves the framework
works with a strategy it has never heard of.
"""
import pandas as pd
import pytest

from mintvyuha.strategies import registry
from mintvyuha.strategies.base import (ParamDef, Reason, Setup, Strategy, TimeframeNeed, check_contract,
                                       resolve_params)


class DummyStrategy:
    """Buys anything whose last close is above its first close. Just enough to satisfy the contract."""
    key = "dummy_momentum"
    name = "Dummy momentum"
    rule_version = "0.1"
    horizons = ("swing",)
    score_range = (0.0, 1.0)
    exit_mode = "trailing"
    description = {"idea": "i", "setup": "s", "entry_exit": "e", "avoid": "a"}

    def param_defs(self):
        return (ParamDef("stop_pct", "Stop distance", "Entry", "%", {"swing": 2.0}, 1.0, 5.0, 0.5, "T1"),
                ParamDef("lookback", "Days loaded", "Data", "days", {"swing": 30}))

    def timeframes(self, horizon, params):
        return (TimeframeNeed("1D", int(params["lookback"]), "setup"),)

    def find_setups(self, symbol, horizon, bars, params, as_of):
        daily = bars["1D"]
        first, last = float(daily["close"].iloc[0]), float(daily["close"].iloc[-1])
        if last <= first:
            return []
        return [Setup(self.key, self.rule_version, symbol, horizon, "1D", "long", entry=last,
                      stop=last * (1 - params["stop_pct"] / 100), score=1.0, reward_to_risk=None,
                      formed_at=as_of, ranking_keys=(last / first,),
                      reasons=(Reason("close above first close", last, first, True),), detail={})]


@pytest.fixture
def dummy():
    strategy = DummyStrategy()
    registry.register(strategy)
    yield strategy
    registry.unregister(strategy.key)


def test_a_new_strategy_plugs_in_through_the_registry(dummy):
    strategy = registry.get("dummy_momentum")                 # the framework only ever asks by key
    assert isinstance(strategy, Strategy)
    params = resolve_params(strategy, "swing")
    assert params == {"stop_pct": 2.0, "lookback": 30}
    (need,) = strategy.timeframes("swing", params)
    assert (need.timeframe, need.lookback_days, need.role) == ("1D", 30, "setup")

    bars = {"1D": pd.DataFrame({"close": [100.0, 101.0, 105.0]})}
    (setup,) = strategy.find_setups("ABC", "swing", bars, params, pd.Timestamp("2026-10-30"))
    assert (setup.symbol, setup.direction, setup.entry, setup.stop) == ("ABC", "long", 105.0, pytest.approx(102.9))


def test_a_key_can_be_registered_only_once(dummy):
    registry.register(dummy)                                  # the same object again is harmless
    with pytest.raises(ValueError, match="already registered"):
        registry.register(DummyStrategy())                    # a different object under the same key is not


def test_unknown_key_is_a_clear_error():
    with pytest.raises(KeyError, match="no strategy registered"):
        registry.get("does_not_exist")


def test_contract_problems_are_reported():
    class Broken(DummyStrategy):
        key = "Bad Key"
        description = {"idea": "only one block"}
        exit_mode = "sometimes"
    problems = check_contract(Broken())
    assert any("key" in p for p in problems)
    assert any("description" in p for p in problems)
    assert any("exit_mode" in p for p in problems)
    with pytest.raises(ValueError, match="does not meet the contract"):
        registry.register(Broken())


def test_parameter_values_are_checked_before_the_strategy_runs(dummy):
    assert resolve_params(dummy, "swing", {"stop_pct": 3.0})["stop_pct"] == 3.0
    with pytest.raises(ValueError, match="outside the allowed range"):
        resolve_params(dummy, "swing", {"stop_pct": 9.0})
    with pytest.raises(ValueError, match="unknown parameter"):
        resolve_params(dummy, "swing", {"not_a_parameter": 1})
    with pytest.raises(ValueError, match="is fixed"):
        resolve_params(dummy, "swing", {"lookback": 60})      # declared without a range
    with pytest.raises(ValueError, match="does not support horizon"):
        resolve_params(dummy, "intraday")


def test_every_installed_plug_in_meets_the_contract():
    keys = registry.load_plugins()
    assert keys, "no plug-in packages were found"
    for key in keys:
        strategy = registry.get(key)
        assert strategy.key == key
        assert check_contract(strategy) == []
        for horizon in strategy.horizons:
            assert resolve_params(strategy, horizon)          # defaults are valid values
