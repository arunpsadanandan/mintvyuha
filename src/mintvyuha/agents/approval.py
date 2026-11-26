"""The user's decision on a proposal: approve, approve with an edit, or reject (FSD AGT-093, AGT-094, AGT-098).

No model is involved. Only the owner of the space decides; a read-only reviewer cannot. Approval creates a
new, immutable parameter version in that user's space and changes nothing else: plans made afterwards use
it, and open trades keep the values they were entered with. Every decision, either way, is written to the
user's research memory, so later proposals are judged against it.
"""
from __future__ import annotations

from dataclasses import asdict

from psycopg.types.json import Jsonb

from mintvyuha.data import memory
from mintvyuha.engine.settings import DEFAULTS, settings_from
from mintvyuha.strategies import registry
from mintvyuha.strategies.base import resolve_params

ACTIONS = {"approve": "approved", "edit": "approved_with_edit", "reject": "rejected"}


class DecisionRefused(Exception):
    """The decision cannot be made as asked. Nothing was changed."""


def _new_version(c, user_id: int, p: dict, value: float, decided_by: str) -> tuple[str, int]:
    """Create the next version with one value changed. Returns (table, version id)."""
    owner, _, key = p["variable_id"].partition(".")
    reason = f"proposal {p['proposal_id']}: {p['variable_id']} {p['current_value']:g} to {value:g}; approved by {decided_by}"
    if p["owner"] == "framework":
        row = c.execute("SELECT version_no, setting_values FROM usr.horizon_versions WHERE user_id = %s AND horizon = %s "
                        "ORDER BY version_no DESC LIMIT 1", (user_id, p["horizon"])).fetchone()
        number, values = row if row else (0, {k: v for k, v in asdict(DEFAULTS[p["horizon"]]).items() if k != "horizon"})
        values = {**values, key: value}
        settings_from(p["horizon"], values)                               # refuses an unknown setting
        vid = c.execute(
            "INSERT INTO usr.horizon_versions (user_id, horizon, version_no, setting_values, reason, author) "
            "VALUES (%s,%s,%s,%s,%s,'metis') RETURNING version_id",
            (user_id, p["horizon"], number + 1, Jsonb(values), reason)).fetchone()[0]
        return "usr.horizon_versions", vid
    registry.load_plugins()
    strategy = registry.get(p["owner"])
    row = c.execute("SELECT version_no, param_values FROM usr.strategy_versions WHERE user_id = %s AND strategy_key = %s "
                    "AND horizon = %s ORDER BY version_no DESC LIMIT 1", (user_id, p["owner"], p["horizon"])).fetchone()
    number, values = row if row else (0, resolve_params(strategy, p["horizon"]))
    values = resolve_params(strategy, p["horizon"], {**values, key: value})    # refuses a value outside its range
    vid = c.execute(
        "INSERT INTO usr.strategy_versions (user_id, strategy_key, horizon, version_no, param_values, reason, author) "
        "VALUES (%s,%s,%s,%s,%s,%s,'metis') RETURNING version_id",
        (user_id, p["owner"], p["horizon"], number + 1, Jsonb(values), reason)).fetchone()[0]
    return "usr.strategy_versions", vid


def _outcome_text(p: dict, status: str, value: float | None, decided_by: str, comment: str | None) -> str:
    held = (p["backtest"] or {}).get("comparison", {}).get("held_out")
    tested = (f" Backtest on held-out trades: {held['baseline']['expectancy_r']:+.2f}R before, "
              f"{held['variant']['expectancy_r']:+.2f}R after ({held['variant']['trades']} trades)." if held else "")
    if status == "approved":
        did = f"approved and applied as proposed ({value:g})"
    elif status == "approved_with_edit":
        did = f"approved with an edit: applied {value:g} where {p['new_value']:g} was proposed"
    else:
        did = "rejected; nothing was changed"
    return (f"Proposal to change {p['variable_id']} from {p['current_value']:g} to {p['new_value']:g} in a "
            f"{p['regime'] or 'unknown'} market was {did}, decided by {decided_by} on {p['session']}. "
            f"Themis score {p['themis_score']:g}, {p['margin']:g} above Hold.{tested}"
            + (f" The user's comment: {comment.strip()}" if comment and comment.strip() else ""))


def decide(c, user_id: int, proposal_id: int, action: str, decided_by: str, comment: str | None = None,
           value: float | None = None) -> dict:
    """Record the user's decision in one transaction. `c` is that user's own session."""
    if action not in ACTIONS:
        raise DecisionRefused(f"the action must be one of {sorted(ACTIONS)}")
    role = c.execute("SELECT role FROM app.users WHERE user_id = %s", (user_id,)).fetchone()
    if role is None or role[0] == "reviewer_ro":
        raise DecisionRefused("a read-only reviewer cannot decide a proposal")
    cur = c.execute(
        "SELECT p.proposal_id, p.horizon, p.session, p.variable_id, p.owner, p.current_value::float8 AS current_value, "
        "p.new_value::float8 AS new_value, p.low::float8 AS low, p.high::float8 AS high, p.tier, "
        "p.themis_score::float8 AS themis_score, p.margin::float8 AS margin, p.status, p.backtest, r.regime "
        "FROM usr.proposals p JOIN usr.agent_runs r USING (agent_run_id) WHERE p.user_id = %s AND p.proposal_id = %s "
        "FOR UPDATE OF p", (user_id, proposal_id))
    row = cur.fetchone()
    if row is None:
        raise DecisionRefused(f"there is no proposal {proposal_id} in this user's space")
    p = dict(zip([d.name for d in cur.description], row))
    if p["status"] != "waiting":
        raise DecisionRefused(f"proposal {proposal_id} was already decided: {p['status']}")

    status, applied, table, version_id = ACTIONS[action], None, None, None
    if action == "edit":
        if value is None:
            raise DecisionRefused("an edit needs the value to apply")
        if p["low"] is not None and not p["low"] <= value <= p["high"]:      # a person is bound by the range only
            raise DecisionRefused(f"{value:g} is outside the allowed range {p['low']:g} to {p['high']:g}")
    if action in ("approve", "edit"):
        applied = p["new_value"] if action == "approve" else float(value)
        try:
            table, version_id = _new_version(c, user_id, p, applied, decided_by)
        except (ValueError, KeyError) as problem:
            raise DecisionRefused(str(problem)) from None

    record = memory.add_record(                                              # AGT-098: every decision becomes evidence
        c, user_id, type="change_outcome", variable_id=p["variable_id"], source=decided_by,
        strategy="all" if p["owner"] == "framework" else p["owner"], regime=p["regime"] or "any",
        text=_outcome_text(p, status, applied, decided_by, comment))
    c.execute(
        "UPDATE usr.proposals SET status = %s, decided_by = %s, decided_at = now(), comment = %s, applied_value = %s, "
        "version_table = %s, version_id = %s, memory_record = %s WHERE proposal_id = %s",
        (status, decided_by, comment, applied, table, version_id, record, proposal_id))
    c.execute("INSERT INTO usr.activity_log (user_id, event, detail) VALUES (%s, %s, %s)",
              (user_id, f"proposal {status}", Jsonb({"proposal_id": proposal_id, "variable_id": p["variable_id"],
                                                     "applied_value": applied, "version_id": version_id,
                                                     "memory_record": record, "decided_by": decided_by})))
    return {"proposal_id": proposal_id, "status": status, "variable_id": p["variable_id"], "applied_value": applied,
            "version_table": table, "version_id": version_id, "memory_record": record}
