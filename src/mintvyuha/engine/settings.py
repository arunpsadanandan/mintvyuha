"""Horizon settings (FSD section 7.2 and 8.4): the framework's own tunable values, the same for every strategy."""
from dataclasses import dataclass, fields, replace
from typing import Any

from mintvyuha.strategies.base import ParamDef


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


# ----------------------------------------------------------------------------- who may change which setting
# The same declaration a strategy gives for its parameters (FSD STF-070, STF-071), for the framework's own values.
# Tiers come from FSD 7.2 and 8.4. A setting with no range is LOCK: only a person changes it, and it is never
# offered to an agent.
def _d(key: str, label: str, group: str, unit: str, low=None, high=None, step=None, tier: str = "LOCK",
       only: str | None = None) -> ParamDef:
    """`only`: the one horizon that uses this setting (ladder values are intraday, the ATR multiplier is swing)."""
    defaults = {h: getattr(s, key) for h, s in DEFAULTS.items() if only in (None, h)}
    return ParamDef(key, label, group, unit, defaults, low, high, step, tier)


SETTING_DEFS = (
    _d("capital", "Capital for this horizon", "Capital and risk", "rupees"),
    _d("risk_per_trade_pct", "Risk per trade", "Capital and risk", "% of capital"),
    _d("max_position_pct", "Largest position", "Capital and risk", "% of capital"),
    _d("max_open_positions", "Most open positions", "Capital and risk", "positions"),
    _d("max_new_entries", "Most new entries a session", "Capital and risk", "entries"),
    _d("drawdown_stop_pct", "Strategy drawdown stop", "Capital and risk", "%"),
    _d("recovery_margin_pct", "Recovery margin before resuming", "Capital and risk", "%"),
    _d("account_stop_pct", "Account-wide limit", "Capital and risk", "%"),
    _d("min_price", "Lowest price traded", "Universe", "rupees"),
    _d("min_turnover", "Lowest average daily turnover", "Universe", "rupees"),
    _d("direction", "Direction", "Setup filters", "long / short / both"),
    _d("min_score", "Minimum setup score", "Setup filters", "points"),     # the strategy's own minimum is the tunable one
    _d("entry_expiry_sessions", "Unfilled entry expires after", "Timing", "sessions", 1, 10, 1, "T2"),
    _d("max_holding_sessions", "Longest holding period", "Timing", "sessions"),
    _d("arm_distance_pct", "Arm distance", "Entry, stop and target", "%"),
    _d("target_r", "Initial target", "Entry, stop and target", "R", 1.5, 4.0, 0.5, "T2"),
    _d("trail_mode", "Trail mode", "Trailing and target", "atr / ladder"),
    _d("atr_multiplier", "ATR trail multiplier", "Trailing and target", "ATR", 1.0, 4.0, 0.5, "T2", only="swing"),
    _d("breakeven_r", "Breakeven point", "Trailing and target", "R", 0.3, 1.5, 0.1, "T1", only="intraday"),
    _d("ladder_step_r", "Ladder step", "Trailing and target", "R", 0.1, 0.5, 0.1, "T1", only="intraday"),
    _d("min_distance_r", "Closest the stop may trail", "Trailing and target", "R", 0.2, 1.0, 0.1, "T1", only="intraday"),
    _d("target_trail_start", "Target moves once this share is covered", "Trailing and target", "ratio", 0.5, 0.95, 0.05, "T1"),
    _d("target_step_r", "Target step", "Trailing and target", "R", 0.25, 1.0, 0.25, "T1"),
    _d("charges_pct", "Charges per side", "Paper fills", "% of value"),
    _d("slippage_pct", "Slippage on stop and market exits", "Paper fills", "%"),
    _d("tick_size", "Tick size", "Paper fills", "rupees"),
)
