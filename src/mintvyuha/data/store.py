"""Saving and reading a user's trading records (FSD sections 5.5, 8.6, 9.2).

Functions that take `c` expect a connection from user_session(), so every row they touch belongs
to the acting user. Functions that take `conn` use the system connection and touch shared tables only.
"""
import json
from dataclasses import asdict, is_dataclass
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb


def _plain(value: Any) -> Any:
    """Anything -> something JSON can hold (timestamps and numpy numbers become text or floats)."""
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    return json.loads(json.dumps(value, default=lambda o: float(o) if hasattr(o, "__float__") else str(o)))


# ----------------------------------------------------------------------------- shared tables (system connection)
def user_id_for(conn, username: str) -> int:
    row = conn.execute("SELECT user_id, status FROM app.users WHERE username = %s", (username,)).fetchone()
    if row is None:
        raise ValueError(f"no user named {username!r}")
    if row[1] != "active":
        raise ValueError(f"user {username!r} is disabled")
    return row[0]


def publish_strategy(conn, strategy) -> None:
    """Admin action: put a registered strategy in the catalog, or refresh its name and rule version."""
    conn.execute(
        "INSERT INTO app.strategy_catalog (strategy_key, name, rule_version) VALUES (%s, %s, %s) "
        "ON CONFLICT (strategy_key) DO UPDATE SET name = EXCLUDED.name, rule_version = EXCLUDED.rule_version, "
        "status = 'published', updated_at = now()",
        (strategy.key, strategy.name, strategy.rule_version),
    )
    conn.execute("INSERT INTO app.audit_log (actor, event, detail) VALUES ('system', 'catalog published', %s)",
                 (Jsonb({"strategy_key": strategy.key, "rule_version": strategy.rule_version}),))


# ----------------------------------------------------------------------------- user space (user_session connection)
def paper_account(c, user_id: int, horizon: str, capital: float) -> int:
    """The user's paper account for a horizon. Created, with its live twin, the first time it is needed."""
    label = f"{horizon} account"
    row = c.execute(
        "SELECT a.account_id FROM usr.accounts a JOIN usr.account_pairs p USING (pair_id) "
        "WHERE p.label = %s AND a.kind = 'paper'", (label,)).fetchone()
    if row:
        return row[0]
    pair = c.execute(
        "INSERT INTO usr.account_pairs (user_id, label, broker, horizon, allocated) "
        "VALUES (%s, %s, 'paper', %s, %s) RETURNING pair_id", (user_id, label, horizon, capital)).fetchone()[0]
    return c.execute("SELECT account_id FROM usr.accounts WHERE pair_id = %s AND kind = 'paper'", (pair,)).fetchone()[0]


def active_strategy_version(c, user_id: int, strategy_key: str, horizon: str, defaults: dict) -> tuple[int, dict]:
    """The user's newest parameter version. Enabling a strategy copies its defaults in as version 1 (STF-060)."""
    status = c.execute("SELECT status FROM app.strategy_catalog WHERE strategy_key = %s", (strategy_key,)).fetchone()
    if status is None or status[0] != "published":
        raise ValueError(f"strategy {strategy_key!r} is not published in the catalog")
    row = c.execute(
        "SELECT version_id, param_values FROM usr.strategy_versions "
        "WHERE strategy_key = %s AND horizon = %s ORDER BY version_no DESC LIMIT 1", (strategy_key, horizon)).fetchone()
    if row:
        return row[0], row[1]
    vid = c.execute(
        "INSERT INTO usr.strategy_versions (user_id, strategy_key, horizon, version_no, param_values, reason, author) "
        "VALUES (%s, %s, %s, 1, %s, 'catalog defaults copied when the strategy was enabled', 'system') "
        "RETURNING version_id", (user_id, strategy_key, horizon, Jsonb(_plain(defaults)))).fetchone()[0]
    return vid, _plain(defaults)


def active_horizon_version(c, user_id: int, horizon: str, defaults: dict) -> tuple[int, dict]:
    row = c.execute(
        "SELECT version_id, setting_values FROM usr.horizon_versions "
        "WHERE horizon = %s ORDER BY version_no DESC LIMIT 1", (horizon,)).fetchone()
    if row:
        return row[0], row[1]
    vid = c.execute(
        "INSERT INTO usr.horizon_versions (user_id, horizon, version_no, setting_values, reason, author) "
        "VALUES (%s, %s, 1, %s, 'system defaults copied on first use', 'system') RETURNING version_id",
        (user_id, horizon, Jsonb(_plain(defaults)))).fetchone()[0]
    return vid, _plain(defaults)


def new_version(c, user_id: int, horizon: str, owner: str, key: str, value: Any, reason: str, author: str,
                strategy=None, defaults: dict | None = None, check=None) -> tuple[str, int]:
    """Create the next version of a user's values with ONE value changed (STF-061, STF-062). Versions are never edited.
    A person's save may change several values in one version: pass them as a dict in `key` and leave `value` None.

    `owner` is "framework" for a horizon setting, otherwise a strategy key. `defaults` are used when the user has
    no version yet. `check(values)` must raise ValueError for values that are not allowed. Returns (table, version id).
    """
    if owner == "framework":
        table, column, where, args = "usr.horizon_versions", "setting_values", "", [user_id, horizon]
    else:
        table, column, where, args = "usr.strategy_versions", "param_values", " AND strategy_key = %s", [user_id, horizon, owner]
    row = c.execute(f"SELECT version_no, {column} FROM {table} WHERE user_id = %s AND horizon = %s{where} "
                    "ORDER BY version_no DESC LIMIT 1", args).fetchone()
    number, values = row if row else (0, dict(defaults or {}))
    values = {**values, **(key if isinstance(key, dict) else {key: value})}          # one value, or several at once
    if check is not None:
        values = check(values) or values
    if owner == "framework":
        vid = c.execute("INSERT INTO usr.horizon_versions (user_id, horizon, version_no, setting_values, reason, author) "
                        "VALUES (%s,%s,%s,%s,%s,%s) RETURNING version_id",
                        (user_id, horizon, number + 1, Jsonb(_plain(values)), reason, author)).fetchone()[0]
    else:
        vid = c.execute("INSERT INTO usr.strategy_versions (user_id, strategy_key, horizon, version_no, param_values, reason, "
                        "author) VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING version_id",
                        (user_id, owner, horizon, number + 1, Jsonb(_plain(values)), reason, author)).fetchone()[0]
    return table, vid


def save_run(c, user_id: int, *, kind: str, horizon: str, strategy_key: str, strategy_version_id: int,
             horizon_version_id: int, account_id: int, date_from, date_to, started_at: datetime,
             sim, extra: dict | None = None) -> int:
    """Store one finished run with everything it produced, in the caller's transaction."""
    summary = {**sim.summary(), **(extra or {})}
    run_id = c.execute(
        "INSERT INTO usr.runs (user_id, kind, horizon, strategy_key, strategy_version_id, horizon_version_id, "
        "account_id, date_from, date_to, status, started_at, summary) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'done', %s, %s) RETURNING run_id",
        (user_id, kind, horizon, strategy_key, strategy_version_id, horizon_version_id, account_id,
         date_from, date_to, started_at, Jsonb(_plain(summary)))).fetchone()[0]

    plan_ids: dict[int, int] = {}                     # the plan object -> its row
    for row in sim.plan_log:
        p = row["plan"]
        snapshot = {"setup": _plain(p.setup) if p.setup is not None else None,
                    "sizing": {"qty": p.qty, "risk_per_share": p.risk_per_share, "rank": p.rank}}
        plan_ids[id(p)] = c.execute(
            "INSERT INTO usr.plans (user_id, run_id, session, horizon, strategy_key, symbol, direction, entry, stop, "
            "target, qty, risk_per_share, score, rank, status, status_reason, snapshot) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING plan_id",
            (user_id, run_id, row["session"], p.horizon, p.strategy_key, p.symbol, p.direction, p.entry, p.stop,
             p.target, p.qty, p.risk_per_share, p.score, p.rank, row["status"], row["status_reason"],
             Jsonb(snapshot))).fetchone()[0]

    position_ids: dict[int, int] = {}                 # the plan object -> its position row
    for pos in sim.closed + list(sim.open.values()):
        pid = c.execute(
            "INSERT INTO usr.positions (user_id, run_id, plan_id, account_id, symbol, direction, qty, entry_price, "
            "entry_ts, initial_stop, stop, target, risk_per_share, sessions_held, status, exit_price, exit_ts, "
            "exit_reason, charges, pnl, pnl_r) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING position_id",
            (user_id, run_id, plan_ids[id(pos.plan)], account_id, pos.symbol, pos.direction, pos.qty,
             float(pos.entry_price), pos.entry_ts, float(pos.initial_stop), float(pos.stop), float(pos.target),
             float(pos.r), pos.sessions_held, pos.status,
             None if pos.exit_price is None else float(pos.exit_price), pos.exit_ts, pos.exit_reason,
             float(pos.charges), None if pos.pnl is None else float(pos.pnl),
             None if pos.pnl_r is None else float(pos.pnl_r))).fetchone()[0]
        position_ids[id(pos.plan)] = pid
        for e in pos.events:
            c.execute(
                "INSERT INTO usr.position_events (user_id, position_id, ts, kind, old_value, new_value, reason) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (user_id, pid, e["ts"], e["kind"], float(e["old"]), float(e["new"]), e["reason"]))

    for o in sim.orders:
        c.execute(
            "INSERT INTO usr.orders (user_id, run_id, plan_id, position_id, ts, symbol, side, order_type, qty, price, "
            "fill_price, status, source, note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (user_id, run_id, plan_ids[id(o["plan"])], position_ids.get(id(o["plan"])), o["ts"], o["symbol"],
             o["side"], o["order_type"], o["qty"], None if o["price"] is None else float(o["price"]),
             None if o["fill_price"] is None else float(o["fill_price"]), o["status"], o["source"], o["note"]))
    for e in sim.stop_events:                         # each drawdown stop and resume, once (PLN-098)
        c.execute(
            "INSERT INTO usr.strategy_stops (user_id, run_id, strategy_key, horizon, session, kind, decided_by, "
            "equity, reference, note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (user_id, run_id, e["strategy_key"], horizon, e["session"], e["kind"], e["by"], e["equity"],
             e["reference"], e["note"]))
    return run_id
