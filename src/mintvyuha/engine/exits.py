"""Exit management (FSD section 8.4): one rule per horizon, for every strategy. Pure functions.

Each function returns the new value; the caller stores the change with its reason.
"""
import math

from mintvyuha.engine.settings import HorizonSettings


def _sign(direction: str) -> int:
    return 1 if direction == "long" else -1


def expand_target(direction: str, entry: float, target: float, r: float, price: float, s: HorizonSettings) -> float:
    """Expanding target (EXE-035): each time price covers `target_trail_start` of the way, the target moves out."""
    sign = _sign(direction)
    while sign * (price - entry) >= s.target_trail_start * sign * (target - entry):
        target += sign * s.target_step_r * r
    return target


def atr_trail(direction: str, stop: float, close: float, atr: float, s: HorizonSettings) -> float:
    """Swing trailing stop (EXE-034): follow the close at a distance of ATR x multiplier. Never loosens."""
    if direction == "long":
        return max(stop, close - s.atr_multiplier * atr)
    return min(stop, close + s.atr_multiplier * atr)


def ladder_trail(direction: str, entry: float, stop: float, r: float, price: float, s: HorizonSettings) -> float:
    """Intraday trailing stop (EXE-032, EXE-033): breakeven first, then one step per step of profit."""
    sign = _sign(direction)
    profit_r = sign * (price - entry) / r
    if profit_r < s.breakeven_r:
        return stop
    steps = math.floor((profit_r - s.breakeven_r) / s.ladder_step_r + 1e-9)
    wanted = entry + sign * steps * s.ladder_step_r * r           # breakeven, then up the ladder
    closest = price - sign * s.min_distance_r * r                 # never nearer to price than this
    candidate = min(wanted, closest) if direction == "long" else max(wanted, closest)
    return max(stop, candidate) if direction == "long" else min(stop, candidate)
