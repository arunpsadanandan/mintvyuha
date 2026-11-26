"""Risk and quota gate (FSD section 7.5): the one deterministic check every entry passes before it is placed."""
from mintvyuha.engine.broker import charges
from mintvyuha.engine.settings import HorizonSettings


def check_entry(value: float, s: HorizonSettings, *, cash: float, open_count: int,
                entries_today: int, frozen: bool) -> str | None:
    """Return None when the entry may go ahead, otherwise the reason it is refused (PLN-081 to PLN-085)."""
    if frozen:
        return "frozen by a drawdown stop"
    if entries_today >= s.max_new_entries:
        return "daily entry limit reached"
    if open_count >= s.max_open_positions:
        return "open position limit reached"
    if value + charges(value, s) > cash:
        return "not enough cash"
    return None
