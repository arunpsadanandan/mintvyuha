"""The variable registry (FSD STF-070 to STF-074, STF-066)."""
from mintvyuha.engine.settings import SETTING_DEFS, HorizonSettings
from mintvyuha.engine.variables import build_registry, check_change, proposable
from mintvyuha.strategies.base import ParamDef, TIERS


class OneParam:
    key, horizons = "any_strategy", ("swing",)

    def param_defs(self):
        return (ParamDef("threshold", "Threshold", "Score", "points", {"swing": 7}, 5, 9, 1, "T1"),
                ParamDef("structure", "Structure", "Rules", "", {"swing": 3}))


def registry(**kw):
    return {v.id: v for v in build_registry("swing", **kw)}


def test_every_horizon_setting_is_declared_once_with_a_known_tier():
    declared = [d.key for d in SETTING_DEFS]
    fields = set(HorizonSettings.__dataclass_fields__) - {"horizon"}
    assert sorted(declared) == sorted(fields)
    assert all(d.tier in TIERS for d in SETTING_DEFS)
    assert all(d.tier == "LOCK" or (d.low is not None and d.high is not None and d.max_step) for d in SETTING_DEFS)


def test_registry_holds_framework_and_strategy_values_with_the_users_current_value():
    r = registry(setting_values={"target_r": 2.5}, strategies={"any_strategy": (OneParam(), {"threshold": 8})})
    assert (r["swing.target_r"].default, r["swing.target_r"].current, r["swing.target_r"].tier) == (2.0, 2.5, "T2")
    assert (r["any_strategy.threshold"].owner, r["any_strategy.threshold"].current) == ("any_strategy", 8)
    assert r["swing.capital"].owner == "framework"


def test_settings_another_horizon_uses_are_left_out():
    swing, intraday = registry(), {v.id for v in build_registry("intraday")}
    assert "swing.atr_multiplier" in swing and "swing.breakeven_r" not in swing
    assert "intraday.breakeven_r" in intraday and "intraday.atr_multiplier" not in intraday


def test_lock_values_are_never_offered_to_an_agent():
    offered = {v["id"] for v in proposable(build_registry("swing", strategies={"any_strategy": (OneParam(), {})}))}
    assert "any_strategy.threshold" in offered and "swing.target_r" in offered
    assert "any_strategy.structure" not in offered and "swing.capital" not in offered


def test_an_agents_change_must_respect_tier_range_and_step():
    r = registry(strategies={"any_strategy": (OneParam(), {})})
    v = r["any_strategy.threshold"]                           # range 5 to 9, step 1, now 7
    assert check_change(v, 8) is None
    assert "outside the allowed range" in check_change(v, 10)
    assert "larger than the allowed step" in check_change(v, 9)
    assert "needs a number" in check_change(v, "8")
    assert "LOCK" in check_change(r["swing.capital"], 2_000_000)
