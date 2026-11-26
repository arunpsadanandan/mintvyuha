"""Horizon settings (FSD section 7.2 and 8.4): the framework's own tunable values, the same for every strategy."""
from dataclasses import dataclass, fields, replace
from typing import Any


@dataclass(frozen=True)
class HorizonSettings:
    horizon: str = "swing"
    # capital and risk (PLN-031 to PLN-037)
    capital: float = 1_000_000.0            # paper capital, in rupees
    risk_per_trade_pct: float = 1.0         # share of capital risked between entry and stop
    max_position_pct: float = 10.0          # largest position, as a share of capital
    max_open_positions: int = 10
    max_new_entries: int = 5                # most new positions opened per session
    drawdown_stop_pct: float = 10.0         # a strategy is frozen when its equity is this far below its reference
    recovery_margin_pct: float = 2.0        # it resumes by itself only after recovering this far above the line
    account_stop_pct: float = 20.0          # the whole account is frozen this far below its reference; owner lifts it
    # universe (PLN-013 to PLN-015)
    min_price: float = 50.0
    min_turnover: float = 50_000_000.0      # 5 crore rupees: average daily value traded over 20 sessions
    # setup filters (PLN-018, PLN-020)
    direction: str = "long"                 # "long", "short" or "both"
    min_score: float | None = None          # None = use the strategy's own minimum
    # timing (PLN-027, PLN-029)
    entry_expiry_sessions: int = 5          # an unfilled entry is cancelled after this many sessions
    max_holding_sessions: int = 20
    # entry and target (PLN-038, PLN-041)
    arm_distance_pct: float = 0.5           # the entry order is placed when price is this close
    target_r: float = 2.0
    # trailing (EXE-041 to EXE-047)
    trail_mode: str = "atr"                 # "atr" (swing) or "ladder" (intraday)
    atr_multiplier: float = 2.0
    breakeven_r: float = 0.7
    ladder_step_r: float = 0.2
    min_distance_r: float = 0.4
    target_trail_start: float = 0.80
    target_step_r: float = 0.5
    # paper fills (EXE-019)
    charges_pct: float = 0.12               # of traded value, per side
    slippage_pct: float = 0.05              # on stop and market exits
    tick_size: float = 0.05


SWING = HorizonSettings()
INTRADAY = replace(SWING, horizon="intraday", direction="both", trail_mode="ladder")
DEFAULTS = {"swing": SWING, "intraday": INTRADAY}


def settings_from(horizon: str, values: dict[str, Any] | None = None) -> HorizonSettings:
    """Defaults for the horizon, overridden by a user's saved values."""
    known = {f.name for f in fields(HorizonSettings)}
    unknown = sorted(set(values or {}) - known)
    if unknown:
        raise ValueError(f"unknown horizon setting(s) {unknown}")
    return replace(DEFAULTS[horizon], **(values or {}))
