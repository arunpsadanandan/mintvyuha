"""Argus, the Market Analyst: labels the market regime by rule; the model only explains it (FSD AGT-040 to AGT-042)."""
from __future__ import annotations

from pydantic import BaseModel, Field

from mintvyuha.agents.run import AgentRun, Hold, Points, Text
from mintvyuha.data.db import user_session
from mintvyuha.engine.regime import MIN_SESSIONS, REGIMES, classify  # noqa: F401  (re-exported)

class RegimeNote(BaseModel):
    summary: Text
    watch_for: Points = Field(default_factory=list)


SYSTEM = """You are Argus, the Market Analyst in MintVyuha, a trading assistant for Indian equities.
The regime label was decided by coded rules and is final: you do not change or question it.
Explain in plain words, for a trader, what the measures show and what to watch for next.
Return ONLY a JSON object: {"summary": "<at most 80 words>", "watch_for": ["<up to 3 short points>"]}."""


def run_argus(run: AgentRun) -> dict:
    index = run.need("argus", "market_index", {"days": 120})
    if len(index["days"]) < MIN_SESSIONS:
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
