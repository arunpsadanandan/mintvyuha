"""Argus, the Market Analyst: labels the market regime by rule; the model only explains it (FSD AGT-040 to AGT-042)."""
from __future__ import annotations

import pandas as pd
from pydantic import BaseModel, Field

from mintvyuha.agents.run import AgentRun, Hold
from mintvyuha.config import AGENTS
from mintvyuha.data.db import user_session

REGIMES = ("trend_up", "trend_down", "sideways", "high_volatility", "crash_window")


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


class RegimeNote(BaseModel):
    summary: str = Field(max_length=600)
    watch_for: list[str] = Field(default_factory=list, max_length=4)


SYSTEM = """You are Argus, the Market Analyst in MintVyuha, a trading assistant for Indian equities.
The regime label was decided by coded rules and is final: you do not change or question it.
Explain in plain words, for a trader, what the measures show and what to watch for next.
Return ONLY a JSON object: {"summary": "<at most 80 words>", "watch_for": ["<up to 3 short points>"]}."""


def run_argus(run: AgentRun) -> dict:
    index = run.need("argus", "market_index", {"days": 120})
    if len(index["days"]) < 25:
        raise Hold(f"only {len(index['days'])} sessions of market data: too few to label the regime")
    regime, measures = classify(index["days"])
    with user_session(run.user_id) as c:
        previous = c.execute(
            "SELECT regime FROM usr.agent_runs WHERE user_id = %s AND horizon = %s AND regime IS NOT NULL "
            "AND session < %s AND source_run_id IS NOT DISTINCT FROM %s ORDER BY session DESC, agent_run_id DESC LIMIT 1",
            (run.user_id, run.horizon, run.session, run.source_run_id)).fetchone()
    changed = previous is not None and previous[0] != regime
    run.log("argus", "rule", "regime rules", measures,
            {"regime": regime, "previous": previous[0] if previous else None, "changed": changed})
    note = run.ask("argus", "explain the regime", SYSTEM,
                   [{"role": "user", "content": f"REGIME (final): {regime}\nMEASURES: {measures}\n"
                                                f"LAST 10 SESSIONS: {index['days'][-10:]}"}], RegimeNote)
    out = {"regime": regime, "measures": measures, "previous": previous[0] if previous else None,
           "changed": changed, "summary": note.summary, "watch_for": note.watch_for}
    if changed:                                        # AGT-042: tuning pauses and the user is asked
        raise HoldWithRegime(f"regime changed from {previous[0]} to {regime}: tuning is paused for your decision", out)
    return out


class HoldWithRegime(Hold):
    """A Hold that still carries what Argus found, so it is stored with the run."""
    def __init__(self, reason: str, regime: dict):
        super().__init__(reason)
        self.regime = regime
