"""The gate: change-control checks in plain code, before any LLM call (FSD AGT-030 to AGT-032).

If any check fails the run ends in Hold and no money is spent on a model.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

import pandas as pd

from mintvyuha.agents import llm
from mintvyuha.config import AGENTS, SETTINGS


@dataclass(frozen=True)
class GateFacts:
    agents_enabled: bool            # the user's kill switch
    budget_ok: bool
    stocks_today: int               # stocks with a daily bar for the session
    stocks_before: int              # ... and for the session before it
    closed_trades: int              # in the scorecard window
    sessions_traded: int            # sessions the run under review has covered so far
    days_since_change: int | None   # since the user's last parameter change; None = never changed


def check(f: GateFacts) -> list[str]:
    """Every reason the gate refuses. An empty list means it passes."""
    a, threshold = AGENTS, SETTINGS["data"]["completeness_threshold"]
    reasons = []
    if not f.agents_enabled:
        reasons.append("the agents are switched off for this user")
    if not f.budget_ok:
        reasons.append("an LLM spending cap is reached")
    if f.stocks_today == 0 or f.stocks_today < threshold * f.stocks_before:
        reasons.append(f"the session's data is not complete ({f.stocks_today} stocks against {f.stocks_before} the "
                       f"session before; {threshold:.0%} needed)")
    if f.closed_trades < a["min_trades"]:
        reasons.append(f"only {f.closed_trades} closed trades in the last {a['window_sessions']} sessions; "
                       f"{a['min_trades']} needed to judge")
    if f.sessions_traded < a["min_sessions"]:
        reasons.append(f"only {f.sessions_traded} sessions traded; {a['min_sessions']} needed to judge")
    if f.days_since_change is not None and f.days_since_change < a["cooldown_days"]:
        reasons.append(f"a parameter changed {f.days_since_change} days ago; the cooldown is {a['cooldown_days']} days")
    return reasons


def window_start(c, session, sessions: int):
    """The first of the last `sessions` trading days up to `session`."""
    rows = c.execute(
        "SELECT DISTINCT (ts AT TIME ZONE 'Asia/Kolkata')::date AS day FROM market.bars_1d "
        "WHERE ts < %s::date + 1 AND ts >= %s::date - %s ORDER BY day DESC LIMIT %s",
        (session, session, sessions * 2 + 10, sessions)).fetchall()
    return rows[-1][0] if rows else session


def gather(c, run) -> GateFacts:
    """Read the facts for one run. `c` is the user's own session."""
    switch = c.execute("SELECT agents_enabled FROM usr.agent_settings WHERE user_id = %s", (run.user_id,)).fetchone()
    days = c.execute(
        "SELECT (ts AT TIME ZONE 'Asia/Kolkata')::date AS day, count(*) FROM market.bars_1d "
        "WHERE ts >= %s::date - 10 AND ts < %s::date + 1 GROUP BY 1 ORDER BY 1 DESC LIMIT 2",
        (run.session, run.session)).fetchall()
    today = days[0][1] if days and days[0][0] == run.session else 0
    before = days[1][1] if len(days) > 1 else (days[0][1] if days and today == 0 else 0)
    closed = c.execute(
        "SELECT count(*) FROM usr.positions WHERE user_id = %s AND run_id IS NOT DISTINCT FROM %s "
        "AND exit_ts <= %s AND (exit_ts AT TIME ZONE 'Asia/Kolkata')::date >= %s",
        (run.user_id, run.source_run_id, run.as_of, window_start(c, run.session, AGENTS["window_sessions"]))).fetchone()[0]
    traded = c.execute(
        "SELECT count(DISTINCT session) FROM usr.plans WHERE user_id = %s AND run_id IS NOT DISTINCT FROM %s "
        "AND session <= %s", (run.user_id, run.source_run_id, run.session)).fetchone()[0]
    changed = c.execute(
        "SELECT max(created_at) FROM (SELECT created_at FROM usr.strategy_versions WHERE user_id = %s AND version_no > 1 "
        "UNION ALL SELECT created_at FROM usr.horizon_versions WHERE user_id = %s AND version_no > 1) v "
        "WHERE created_at <= %s", (run.user_id, run.user_id, run.as_of)).fetchone()[0]
    return GateFacts(
        agents_enabled=True if switch is None else switch[0],
        budget_ok=llm.budget_left(c, run.user_id)[0],
        stocks_today=today, stocks_before=before, closed_trades=closed, sessions_traded=traded,
        days_since_change=None if changed is None else (run.as_of - pd.Timestamp(changed)).days)


def run_gate(run) -> None:
    """Pass silently, or raise Hold with every reason. Logged either way."""
    from mintvyuha.agents.run import Hold
    from mintvyuha.data.db import user_session
    with user_session(run.user_id) as c:
        facts = gather(c, run)
    reasons = check(facts)
    run.log("gate", "gate", "change-control checks", asdict(facts), {"passed": not reasons, "reasons": reasons})
    if reasons:
        raise Hold("gate: " + "; ".join(reasons))
