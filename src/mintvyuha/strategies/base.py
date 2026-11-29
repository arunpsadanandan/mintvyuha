"""The contract every strategy plug-in meets (FSD sections 5.2 and 5.3).

Framework code talks to a strategy only through the names defined here. A strategy receives
closed bars and parameter values and returns setups. It never sizes, exits, places orders
or reads user data.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import pandas as pd

HORIZONS = ("swing", "intraday")
TIERS = ("T1", "T2", "LOCK")            # who may change a parameter (FSD STF-072 to STF-074)
EXIT_MODES = ("trailing", "fixed")
DESCRIPTION_BLOCKS = ("idea", "setup", "entry_exit", "avoid")


@dataclass(frozen=True)
class ParamDef:
    """One tunable number of a strategy (FSD STF-012)."""
    key: str
    label: str
    group: str
    unit: str
    default: dict[str, Any]              # horizon -> default value
    low: float | None = None             # allowed range; None = fixed
    high: float | None = None
    max_step: float | None = None        # largest single change an agent may make
    tier: str = "LOCK"
    cooldown_days: int = 0


@dataclass(frozen=True)
class TimeframeNeed:
    """Bars a strategy needs for one horizon (FSD STF-011)."""
    timeframe: str                       # "1D", "1W", "1H", "15M", "5M"
    lookback_days: int
    role: str                            # "setup" (traded) or "context"


@dataclass(frozen=True)
class Reason:
    """One rule that was checked, with what was measured (FSD STF-039)."""
    rule: str
    value: Any
    threshold: Any
    passed: bool


@dataclass(frozen=True)
class Setup:
    """What a strategy offers the planner (FSD STF-030 to STF-040)."""
    strategy_key: str
    rule_version: str
    symbol: str
    horizon: str
    timeframe: str
    direction: str                       # "long" or "short"
    entry: float                         # limit price
    stop: float                          # initial stop
    score: float                         # on the strategy's declared scale
    reward_to_risk: float | None         # room available in R; None = no obstacle found
    formed_at: Any                       # when the setup became valid
    ranking_keys: tuple[float, ...]      # tie-breakers after score; higher is better
    reasons: tuple[Reason, ...]
    detail: dict[str, Any]               # strategy-specific; the framework stores it and never reads it


@runtime_checkable
class Strategy(Protocol):
    key: str
    name: str
    rule_version: str
    description: dict[str, str]          # the four DESCRIPTION_BLOCKS
    horizons: tuple[str, ...]
    score_range: tuple[float, float]
    exit_mode: str

    def param_defs(self) -> tuple[ParamDef, ...]: ...

    def timeframes(self, horizon: str, params: dict[str, Any]) -> tuple[TimeframeNeed, ...]: ...

    def find_setups(self, symbol: str, horizon: str, bars: dict[str, pd.DataFrame],
                    params: dict[str, Any], as_of: pd.Timestamp) -> list[Setup]: ...

    # Optional, not part of the contract check: how one of this strategy's setups is drawn on a price chart.
    # chart_marks(detail) takes a Setup.detail as it was stored with a plan and returns
    #   {"area": {"label": str, "low": float, "high": float, "from": <timestamp>},
    #    "events": [{"at": <timestamp>, "title": str, "text": str}, ...]}
    # A strategy without it is charted with its entry, stop and target only.


def resolve_params(strategy: Strategy, horizon: str, values: dict[str, Any] | None = None) -> dict[str, Any]:
    """Defaults for the horizon, overridden by `values`. Refuses unknown keys and out-of-range values (FSD STF-019)."""
    if horizon not in strategy.horizons:
        raise ValueError(f"{strategy.key} does not support horizon {horizon!r}")
    defs = {d.key: d for d in strategy.param_defs()}
    values = values or {}
    unknown = sorted(set(values) - set(defs))
    if unknown:
        raise ValueError(f"{strategy.key}: unknown parameter(s) {unknown}")
    out = {}
    for key, d in defs.items():
        value = values.get(key, d.default[horizon])
        if d.low is not None and value < d.low or d.high is not None and value > d.high:
            raise ValueError(f"{strategy.key}.{key} = {value} is outside the allowed range {d.low} to {d.high}")
        if d.low is None and d.high is None and value != d.default[horizon]:
            raise ValueError(f"{strategy.key}.{key} is fixed at {d.default[horizon]}")
        out[key] = value
    return out


def check_contract(strategy: Any) -> list[str]:
    """Return every way `strategy` breaks the contract; an empty list means it conforms."""
    problems = []
    for name in ("key", "name", "rule_version", "description", "horizons", "score_range", "exit_mode",
                 "param_defs", "timeframes", "find_setups"):
        if not hasattr(strategy, name):
            problems.append(f"missing {name}")
    if problems:
        return problems
    if not re.fullmatch(r"[a-z][a-z0-9_]*", strategy.key):
        problems.append(f"key {strategy.key!r} must be lower-case letters, digits and underscores")
    if not strategy.horizons or not set(strategy.horizons) <= set(HORIZONS):
        problems.append(f"horizons must be chosen from {HORIZONS}")
    if strategy.exit_mode not in EXIT_MODES:
        problems.append(f"exit_mode must be one of {EXIT_MODES}")
    if not strategy.score_range[0] < strategy.score_range[1]:
        problems.append("score_range must be (lowest, highest)")
    if set(strategy.description) != set(DESCRIPTION_BLOCKS):
        problems.append(f"description needs exactly the blocks {DESCRIPTION_BLOCKS}")
    seen = set()
    for d in strategy.param_defs():
        if d.key in seen:
            problems.append(f"parameter {d.key} is declared twice")
        seen.add(d.key)
        if d.tier not in TIERS:
            problems.append(f"parameter {d.key}: tier must be one of {TIERS}")
        for h in strategy.horizons:
            if h not in d.default:
                problems.append(f"parameter {d.key}: no default for {h}")
            elif d.low is not None and d.high is not None and not d.low <= d.default[h] <= d.high:
                problems.append(f"parameter {d.key}: default for {h} is outside its range")
    for h in strategy.horizons:
        try:
            needs = strategy.timeframes(h, resolve_params(strategy, h))
        except Exception as exc:                      # a broken declaration is a contract problem
            problems.append(f"timeframes({h}) failed: {exc}")
            continue
        if not any(n.role == "setup" for n in needs):
            problems.append(f"horizon {h}: no setup timeframe declared")
    return problems
