"""Market regime by coded rule (FSD AGT-040, AGT-041): one label from the equal-weight index of all stocks.

Pure functions. Argus uses them for the session under review; the backtest comparison uses them to label
every session, so results can be split by the regime a trade was entered in.
"""
import pandas as pd

from mintvyuha.config import AGENTS

REGIMES = ("trend_up", "trend_down", "sideways", "high_volatility", "crash_window")
MIN_SESSIONS = 25             # fewer index days than this cannot be labelled


def classify(days: list[dict]) -> tuple[str, dict]:
    """The regime from the equal-weight index. Checked in order of severity; the first rule that fits wins."""
    r = AGENTS["regime"]
    frame = pd.DataFrame(days)
    move, level = frame["move_pct"], frame["level"]
    worst_day = float(move.tail(5).min())
    five_day = float((level.iloc[-1] / level.iloc[-6] - 1) * 100) if len(level) > 5 else 0.0
    vol_10, vol_60 = float(move.tail(10).std()), float(move.tail(60).std())
    twenty_day = float((level.iloc[-1] / level.iloc[-21] - 1) * 100) if len(level) > 20 else 0.0
    sma_20, sma_50 = float(level.tail(20).mean()), float(level.tail(50).mean())
    last = float(level.iloc[-1])
    measures = {"worst_day_of_5_pct": round(worst_day, 2), "move_5d_pct": round(five_day, 2),
                "move_20d_pct": round(twenty_day, 2), "vol_10d": round(vol_10, 3), "vol_60d": round(vol_60, 3),
                "level": round(last, 2), "sma_20": round(sma_20, 2), "sma_50": round(sma_50, 2),
                "sessions_used": len(frame)}
    if worst_day <= r["crash_day_pct"] or five_day <= r["crash_5d_pct"]:
        return "crash_window", measures
    if vol_60 > 0 and vol_10 >= r["high_vol_ratio"] * vol_60:
        return "high_volatility", measures
    if twenty_day >= r["trend_20d_pct"] and last > sma_20 > sma_50:
        return "trend_up", measures
    if twenty_day <= -r["trend_20d_pct"] and last < sma_20 < sma_50:
        return "trend_down", measures
    return "sideways", measures


def label_sessions(days: list[dict]) -> dict:
    """{session date: regime as known at that day's close}, for every day with enough history behind it."""
    return {days[i]["day"]: classify(days[: i + 1])[0] for i in range(MIN_SESSIONS - 1, len(days))}
