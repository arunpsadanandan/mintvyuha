"""The variable registry: every tunable value with its range, step, tier and current value (FSD STF-070 to STF-074).

Nothing is written by hand here. Framework entries come from the horizon settings' declaration and
strategy entries from each strategy's own `param_defs()`, so the registry cannot drift from the code.
IDs: "<horizon>.<setting>" for framework values, "<strategy key>.<parameter>" for strategy values.
"""
from dataclasses import asdict, dataclass
from typing import Any

from mintvyuha.engine.settings import SETTING_DEFS
from mintvyuha.strategies.base import ParamDef, Strategy


@dataclass(frozen=True)
class Variable:
    id: str
    owner: str                    # "framework" or a strategy key
    key: str
    horizon: str
    label: str
    group: str
    unit: str
    tier: str                     # T1: agent may change within bounds; T2: agent proposes; LOCK: person only
    low: float | None
    high: float | None
    max_step: float | None        # largest single change an agent may make
    cooldown_days: int
    default: Any
    current: Any


def _variable(owner: str, prefix: str, horizon: str, d: ParamDef, values: dict[str, Any]) -> Variable:
    default = d.default[horizon]
    return Variable(f"{prefix}.{d.key}", owner, d.key, horizon, d.label, d.group, d.unit, d.tier, d.low, d.high,
                    d.max_step, d.cooldown_days, default, values.get(d.key, default))


def build_registry(horizon: str, setting_values: dict[str, Any] | None = None,
                   strategies: dict[str, tuple[Strategy, dict[str, Any]]] | None = None) -> list[Variable]:
    """Framework settings first, then each strategy's parameters. `values` are a user's saved values."""
    out = [_variable("framework", horizon, horizon, d, setting_values or {}) for d in SETTING_DEFS
           if horizon in d.default]
    for key, (strategy, values) in (strategies or {}).items():
        if horizon in strategy.horizons:
            out += [_variable(key, key, horizon, d, values or {}) for d in strategy.param_defs()]
    return out


def proposable(registry: list[Variable]) -> list[dict]:
    """What an agent may see as candidates: LOCK entries are never offered to a model (STF-074)."""
    return [asdict(v) for v in registry if v.tier != "LOCK"]


def check_change(v: Variable, new_value: Any) -> str | None:
    """Why an agent's change to `v` is not allowed, or None when it is within the rules (STF-066)."""
    if v.tier == "LOCK":
        return f"{v.id} is LOCK: only a person may change it"
    if v.low is None or v.high is None:
        return f"{v.id} has no allowed range"
    if not isinstance(new_value, (int, float)) or isinstance(new_value, bool):
        return f"{v.id} needs a number"
    if not v.low <= new_value <= v.high:
        return f"{v.id} = {new_value} is outside the allowed range {v.low} to {v.high}"
    if v.max_step is not None and abs(new_value - v.current) > v.max_step + 1e-9:
        return f"{v.id}: a change of {abs(new_value - v.current):g} is larger than the allowed step {v.max_step:g}"
    return None
