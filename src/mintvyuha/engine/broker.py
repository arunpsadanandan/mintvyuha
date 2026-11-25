"""Paper broker fill rules (FSD section 8.2): what one price bar does to an order. Pure functions.

One bar gives open, high and low. The stop is always checked before the target, so when a single bar
contains both, the trade is taken as stopped out (EXE-004).
"""
from mintvyuha.engine.settings import HorizonSettings


def is_armed(direction: str, entry: float, price: float, s: HorizonSettings) -> bool:
    """The entry order is placed once price is within the arm distance of the entry (EXE-002)."""
    distance_pct = (price - entry) / entry * 100 if direction == "long" else (entry - price) / entry * 100
    return distance_pct <= s.arm_distance_pct


def entry_fill(direction: str, entry: float, bar_open: float, bar_high: float, bar_low: float) -> float | None:
    """Limit entry (EXE-012). A bar that opens beyond the limit fills at the open, which is the better price."""
    if direction == "long":
        return min(entry, bar_open) if bar_low <= entry else None
    return max(entry, bar_open) if bar_high >= entry else None


def exit_fill(direction: str, stop: float, target: float, bar_open: float, bar_high: float, bar_low: float,
              s: HorizonSettings) -> tuple[str, float] | None:
    """Stop or target hit inside one bar. Returns (reason, price) or None."""
    slip = s.slippage_pct / 100
    if direction == "long":
        if bar_open <= stop:
            return "stop", bar_open * (1 - slip)          # gapped through the stop: filled at the open
        if bar_low <= stop:
            return "stop", stop * (1 - slip)
        if bar_high >= target:
            return "target", max(target, bar_open)
        return None
    if bar_open >= stop:
        return "stop", bar_open * (1 + slip)
    if bar_high >= stop:
        return "stop", stop * (1 + slip)
    if bar_low <= target:
        return "target", min(target, bar_open)
    return None


def charges(value: float, s: HorizonSettings) -> float:
    """Charges for one side of a trade (EXE-019)."""
    return abs(value) * s.charges_pct / 100
