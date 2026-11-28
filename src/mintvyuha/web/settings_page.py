"""What the Settings pages read and change (FSD section 12.5).

My settings act inside the user's own space (user_session). System pages are for the admin role only and use the
system connection, which never reads a user's trading data: the admin sees users, the catalog, loads and totals.
Long-lived keys stay in .env; a page shows a masked value and a status, never the key (SET-003).
"""
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from mintvyuha.agents import athena, llm, metis, themis
from mintvyuha.config import AGENTS, LLM, LLM_API_KEY, LLM_BUDGET, RETRIEVAL, ROOT, SETTINGS
from mintvyuha.engine.settings import DEFAULTS, SETTING_DEFS
from mintvyuha.strategies import registry
from mintvyuha.web import auth, queries

MINE = (("profile", "Profile & security"), ("broker", "Broker & accounts"), ("notify", "Notifications & alerts"),
        ("agents", "AI agents"), ("guardrails", "Account guardrails"))
SYSTEM = (("users", "Users & roles"), ("catalog", "Strategy catalog"), ("data", "Data & schedule"),
          ("providers", "Market data providers"), ("llm", "LLM & agents"), ("alerts", "Notifications"),
          ("security", "Security & backup"), ("setup", "First-run setup"))
ROLES = (("admin", "System settings, users, strategy catalog, loads · no access to other trading spaces"),
         ("trader", "Full control of own space"),
         ("reviewer_ro", "Shared pages + read-only granted space"))
# The events of FSD section 13. Nothing is sent yet: no channel is connected in this build.
EVENTS = (("Trading", "Plan ready", "info"), ("Trading", "Entry placed / filled", "info"), ("Trading", "Stop-loss hit", "medium"),
          ("Trading", "Target hit", "info"), ("Trading", "Trailing SL moved", "info"), ("Trading", "Order rejected", "high"),
          ("Risk", "Account-wide limit hit", "high"), ("Risk", "Kill switch used", "high"),
          ("AI", "Proposal waiting for approval", "medium"), ("AI", "Change approved or rejected", "info"),
          ("AI", "Review ended in Hold", "info"), ("System", "Data late / quality failed", "medium"))
SYSTEM_EVENTS = (("Data load failed", "high"), ("Data-quality gate failed", "high"), ("Agent run failed", "medium"),
                 ("Backup failed", "high"), ("Disk above 80 %", "medium"), ("New user signed in first time", "info"))


class Refused(ValueError):
    """The change was not allowed; the message says why in plain words."""


def masked(secret: str) -> str:
    return "not set" if not secret else "••••" + secret[-3:]


# ----------------------------------------------------------------------------- my settings
def profile(conn, user: dict, token_id: str | None) -> dict:
    name, email, created = conn.execute("SELECT display_name, email, created_at FROM app.users WHERE user_id = %s",
                                        (user["user_id"],)).fetchone()
    sessions = conn.execute("SELECT session_id, created_at, last_seen, expires_at FROM app.sessions "
                            "WHERE user_id = %s AND expires_at > now() ORDER BY last_seen DESC", (user["user_id"],)).fetchall()
    changed = conn.execute("SELECT max(at) FROM app.audit_log WHERE actor = %s AND event IN ('password set', 'password changed')",
                           (user["username"],)).fetchone()[0]
    return {"display_name": name or "", "email": email or "", "created": created, "password_changed": changed,
            "sessions": [{"mine": s[0] == token_id, "created": s[1], "seen": s[2], "expires": s[3]} for s in sessions],
            "min_length": auth.MIN_PASSWORD_LENGTH, "session_hours": auth.SESSION_HOURS}


def save_profile(conn, user: dict, display_name: str, email: str) -> None:
    display_name, email = display_name.strip(), email.strip()
    if not 1 <= len(display_name) <= 60:
        raise Refused("the display name needs 1 to 60 characters")
    if email and ("@" not in email or len(email) > 120 or " " in email):
        raise Refused("that does not look like an email address")
    conn.execute("UPDATE app.users SET display_name = %s, email = %s WHERE user_id = %s",
                 (display_name, email or None, user["user_id"]))
    conn.execute("INSERT INTO app.audit_log (actor, event) VALUES (%s, 'profile changed')", (user["username"],))


def change_password(conn, user: dict, current: str, new: str, confirm: str, token_id: str | None) -> None:
    stored = conn.execute("SELECT password_hash FROM app.users WHERE user_id = %s", (user["user_id"],)).fetchone()[0]
    if not auth.password_matches(stored, current):
        raise Refused("the current password is not right")
    if new != confirm:
        raise Refused("the new password and its confirmation differ")
    if len(new) < auth.MIN_PASSWORD_LENGTH:
        raise Refused(f"the new password needs at least {auth.MIN_PASSWORD_LENGTH} characters")
    conn.execute("UPDATE app.users SET password_hash = %s, failed_logins = 0 WHERE user_id = %s",
                 (auth.hash_password(new), user["user_id"]))
    conn.execute("DELETE FROM app.sessions WHERE user_id = %s AND session_id IS DISTINCT FROM %s", (user["user_id"], token_id))
    conn.execute("INSERT INTO app.audit_log (actor, event) VALUES (%s, 'password changed')", (user["username"],))


def sign_out_others(conn, user: dict, token_id: str | None) -> int:
    return conn.execute("DELETE FROM app.sessions WHERE user_id = %s AND session_id IS DISTINCT FROM %s",
                        (user["user_id"], token_id)).rowcount


def broker(c, run: dict | None) -> dict:
    """Linked accounts with their paper mirror (SET-011, SET-012). `c` is the user's own session."""
    rows = c.execute(
        "SELECT p.label, p.broker, p.horizon, p.allocated::float8, p.mode, a.account_id, a.cash::float8 "
        "FROM usr.account_pairs p JOIN usr.accounts a USING (pair_id) WHERE a.kind = 'paper' ORDER BY p.pair_id").fetchall()
    used_by = c.execute("SELECT account_id FROM usr.runs WHERE run_id = %s", (run["run_id"],)).fetchone()[0] if run else None
    invested = sum(h["invested"] for h in queries.holdings(c, run)) if run else 0.0
    accounts = [{"label": r[0], "broker": r[1], "horizon": r[2], "allocated": r[3], "mode": r[4],
                 "used": invested if r[5] == used_by else 0.0, "active": r[5] == used_by} for r in rows]
    return {"accounts": accounts, "capital": sum(a["allocated"] for a in accounts),
            "free_horizons": [h for h in DEFAULTS if h not in {a["horizon"] for a in accounts}],
            "cash": sum(a["allocated"] - a["used"] for a in accounts)}


def link_account(c, user_id: int, horizon: str, allocated: str) -> str:
    """Add the paper account of a horizon with its capital (SET-012). One account per horizon in this build; a run
    of that horizon then trades in it. The live twin is created with it and stays unused."""
    if horizon not in DEFAULTS:
        raise Refused("choose swing or intraday")
    try:
        amount = float(allocated.replace(",", ""))
    except ValueError:
        raise Refused("the allocation is not a number") from None
    if not 10_000 <= amount <= 100_000_000:
        raise Refused("the allocation must be between ₹10,000 and ₹10,00,00,000")
    label = f"{horizon} account"
    if c.execute("SELECT 1 FROM usr.account_pairs WHERE label = %s", (label,)).fetchone():
        raise Refused(f"the {label} already exists")
    c.execute("INSERT INTO usr.account_pairs (user_id, label, broker, horizon, allocated) VALUES (%s, %s, 'paper', %s, %s)",
              (user_id, label, horizon, amount))
    c.execute("INSERT INTO usr.activity_log (user_id, event) VALUES (%s, %s)", (user_id, f"{label} linked with ₹{amount:,.0f} on paper"))
    return f"The {label} was added on paper with ₹{amount:,.0f}."


def tier_counts(c) -> dict[str, int]:
    """How many values sit in each tier, from the declarations (SET-015)."""
    registry.load_plugins()
    counts = {"T1": 0, "T2": 0, "LOCK": 0}
    for d in SETTING_DEFS:
        counts[d.tier] += len(d.default)
    for (key,) in c.execute("SELECT DISTINCT strategy_key FROM usr.strategy_versions").fetchall():
        if key in registry.keys():
            strategy = registry.get(key)
            for d in strategy.param_defs():
                counts[d.tier] += len(strategy.horizons)
    return counts


def agents(c, user_id: int) -> dict:
    row = c.execute("SELECT agents_enabled, day_usd::float8, month_usd::float8 FROM usr.agent_settings WHERE user_id = %s",
                    (user_id,)).fetchone()
    _, numbers = llm.budget_left(c, user_id)
    reviews, last = c.execute("SELECT count(*), max(started_at) FROM usr.agent_runs").fetchone()
    return {"enabled": row[0] if row else True, "day_usd": row[1] if row else None, "month_usd": row[2] if row else None,
            "numbers": numbers, "model": LLM["model"], "limits": AGENTS, "budget": LLM_BUDGET, "tiers": tier_counts(c),
            "reviews": reviews, "last": last, "horizons": sorted({r[0] for r in c.execute("SELECT DISTINCT horizon FROM usr.agent_runs")})}


def save_agents(c, user_id: int, enabled: bool, day_usd: str, month_usd: str) -> None:
    """The user's own switch and lower caps. A cap may not be above the admin's limit (LLM-004)."""
    def cap(text: str, limit: float, name: str) -> float | None:
        if text.strip() == "":
            return None
        try:
            value = round(float(text), 2)
        except ValueError:
            raise Refused(f"the {name} cap is not a number") from None
        if not 0 <= value <= limit:
            raise Refused(f"the {name} cap must be between 0 and the admin limit of {limit:g}")
        return value
    day, month = cap(day_usd, LLM_BUDGET["day_per_user"], "daily"), cap(month_usd, LLM_BUDGET["month_all_users"], "monthly")
    c.execute("INSERT INTO usr.agent_settings (user_id, agents_enabled, day_usd, month_usd) VALUES (%s, %s, %s, %s) "
              "ON CONFLICT (user_id) DO UPDATE SET agents_enabled = EXCLUDED.agents_enabled, day_usd = EXCLUDED.day_usd, "
              "month_usd = EXCLUDED.month_usd, updated_at = now()", (user_id, enabled, day, month))
    c.execute("INSERT INTO usr.activity_log (user_id, event) VALUES (%s, %s)",
              (user_id, f"agent settings saved: agents {'on' if enabled else 'off'}, day cap {day}, month cap {month}"))


def guardrails(c, run: dict | None) -> dict:
    """Limits across horizons with the usage of the run being viewed (SET-016). Limits are edited in Planners."""
    values = {}
    for horizon in DEFAULTS:
        row = c.execute("SELECT setting_values FROM usr.horizon_versions WHERE horizon = %s ORDER BY version_no DESC LIMIT 1",
                        (horizon,)).fetchone()
        values[horizon] = {**{d.key: d.default[horizon] for d in SETTING_DEFS if horizon in d.default}, **(row[0] if row else {})}
    held = queries.holdings(c, run) if run else []
    invested = sum(h["invested"] for h in held)
    capital = sum(v["capital"] for v in values.values())
    biggest = max((h["invested"] for h in held), default=0.0)
    mine = values[run["horizon"]] if run else None
    limits = [
        {"label": "Account-wide loss limit", "value": " · ".join(f"{h} {v['account_stop_pct']:g} %" for h, v in values.items()),
         "note": "of that horizon's capital; new entries stop when it is reached", "now": None},
        {"label": "Max total exposure", "value": f"₹{capital:,.0f}", "note": "capital of both horizons", "now": f"₹{invested:,.0f}"},
        {"label": "Max open positions", "value": str(sum(v["max_open_positions"] for v in values.values())),
         "note": " + ".join(f"{h} {v['max_open_positions']}" for h, v in values.items()), "now": str(len(held))},
        {"label": "Max per symbol", "value": " · ".join(f"{h} {v['max_position_pct']:g} %" for h, v in values.items()),
         "note": "of that horizon's capital",
         "now": f"{100 * biggest / mine['capital']:.1f} %" if mine and mine["capital"] else None},
    ]
    stops = c.execute("SELECT session, kind, strategy_key, horizon, decided_by FROM usr.strategy_stops "
                      "WHERE run_id IS NOT DISTINCT FROM %s ORDER BY stop_id DESC LIMIT 20", (run["run_id"] if run else None,)).fetchall()
    return {"limits": limits, "stops": [dict(zip(("session", "kind", "strategy", "horizon", "by"), s)) for s in stops]}


# ----------------------------------------------------------------------------- system pages (admin; system connection)
def users(conn) -> dict:
    people = conn.execute(
        "SELECT u.user_id, u.username, u.display_name, u.role, u.status, u.failed_logins, u.expires_at, u.password_hash IS NOT NULL, "
        "(SELECT max(created_at) FROM app.sessions s WHERE s.user_id = u.user_id), "
        "(SELECT max(at) FROM app.audit_log a WHERE a.actor = u.username AND a.event = 'signed in') "
        "FROM app.users u ORDER BY u.role, u.username").fetchall()
    keys = ("user_id", "username", "display_name", "role", "status", "failed", "expires", "has_password", "session", "last")
    grants = conn.execute(
        "SELECT r.username, o.username, g.created_at, g.expires_at, g.expires_at <= now() FROM app.reviewer_grants g "
        "JOIN app.users r ON r.user_id = g.reviewer_id JOIN app.users o ON o.user_id = g.owner_id ORDER BY 1, 2").fetchall()
    return {"users": [dict(zip(keys, p)) for p in people], "roles": ROLES,
            "grants": [dict(zip(("reviewer", "owner", "granted", "expires", "expired"), g)) for g in grants],
            "policy": {"lock_after": auth.MAX_FAILED_SIGN_INS, "min_length": auth.MIN_PASSWORD_LENGTH}}


def _audit(conn, actor: str, event: str) -> None:
    conn.execute("INSERT INTO app.audit_log (actor, event) VALUES (%s, %s)", (actor, event))


def _person(conn, username: str) -> tuple:
    row = conn.execute("SELECT user_id, role, status FROM app.users WHERE username = %s", (username,)).fetchone()
    if row is None:
        raise Refused(f"there is no user named {username}")
    return row


def admin_action(conn, admin: dict, action: str, f: dict[str, str]) -> str:
    """One admin change to users or reviewer access (USR-001, SET-020). Every change is written to the audit log."""
    name = f.get("username", "").strip().lower()
    if action == "user_add":
        if not (3 <= len(name) <= 32 and name.replace("_", "").isalnum() and name[0].isalpha()):
            raise Refused("a username needs 3 to 32 letters, digits or underscores, starting with a letter")
        if f.get("role") not in {r for r, _ in ROLES}:
            raise Refused("choose one of the three roles")
        if conn.execute("SELECT 1 FROM app.users WHERE username = %s", (name,)).fetchone():
            raise Refused(f"{name} already exists")
        if len(f.get("password", "")) < auth.MIN_PASSWORD_LENGTH:
            raise Refused(f"the first password needs at least {auth.MIN_PASSWORD_LENGTH} characters")
        conn.execute("INSERT INTO app.users (username, display_name, role, password_hash) VALUES (%s, %s, %s, %s)",
                     (name, f.get("display_name", "").strip() or name, f["role"], auth.hash_password(f["password"])))
        _audit(conn, admin["username"], f"user {name} created as {f['role']}")
        return f"User {name} created as {f['role']}. Give them the first password; they can change it in Profile & security."
    if action in ("user_disable", "user_enable", "user_unlock", "user_password", "user_drop"):
        user_id, role, _ = _person(conn, name)
        if user_id == admin["user_id"] and action in ("user_disable", "user_drop"):
            raise Refused("you cannot disable or drop the account you are signed in with")
        if action == "user_password":
            if len(f.get("password", "")) < auth.MIN_PASSWORD_LENGTH:
                raise Refused(f"the password needs at least {auth.MIN_PASSWORD_LENGTH} characters")
            conn.execute("UPDATE app.users SET password_hash = %s, failed_logins = 0 WHERE user_id = %s",
                         (auth.hash_password(f["password"]), user_id))
            conn.execute("DELETE FROM app.sessions WHERE user_id = %s", (user_id,))
            _audit(conn, admin["username"], f"password of {name} reset")
            return f"Password of {name} reset; their open sessions were signed out."
        if action == "user_drop":
            if f.get("confirm", "").strip().lower() != name:
                raise Refused(f"to drop {name}, type the username in the confirmation box")
            conn.execute("DELETE FROM app.users WHERE user_id = %s", (user_id,))      # their whole space goes with them
            _audit(conn, admin["username"], f"user {name} ({role}) dropped with everything in their space")
            return f"User {name} dropped, with everything in their space."
        if action == "user_unlock":
            conn.execute("UPDATE app.users SET failed_logins = 0 WHERE user_id = %s", (user_id,))
            _audit(conn, admin["username"], f"user {name} unlocked")
            return f"{name} unlocked."
        status = "disabled" if action == "user_disable" else "active"
        conn.execute("UPDATE app.users SET status = %s WHERE user_id = %s", (status, user_id))
        if status == "disabled":
            conn.execute("DELETE FROM app.sessions WHERE user_id = %s", (user_id,))
        _audit(conn, admin["username"], f"user {name} set to {status}")
        return f"{name} is now {status}."
    if action in ("grant", "revoke"):
        reviewer_id, reviewer_role, _ = _person(conn, f.get("reviewer", "").strip().lower())
        owner_id, owner_role, _ = _person(conn, f.get("owner", "").strip().lower())
        if action == "revoke":
            conn.execute("DELETE FROM app.reviewer_grants WHERE reviewer_id = %s AND owner_id = %s", (reviewer_id, owner_id))
            _audit(conn, admin["username"], f"reviewer access of {f['reviewer']} to {f['owner']} revoked")
            return f"{f['reviewer']} can no longer read {f['owner']}'s space."
        if reviewer_role != "reviewer_ro" or owner_role != "trader":
            raise Refused("access is granted from a trader's space to a reviewer_ro user")
        try:
            days = int(f.get("days", "30"))
        except ValueError:
            raise Refused("the number of days is not a whole number") from None
        if not 1 <= days <= 365:
            raise Refused("access lasts between 1 and 365 days")
        until = datetime.now(timezone.utc) + timedelta(days=days)
        conn.execute("INSERT INTO app.reviewer_grants (reviewer_id, owner_id, expires_at) VALUES (%s, %s, %s) "
                     "ON CONFLICT (reviewer_id, owner_id) DO UPDATE SET expires_at = EXCLUDED.expires_at", (reviewer_id, owner_id, until))
        _audit(conn, admin["username"], f"reviewer access of {f['reviewer']} to {f['owner']} granted for {days} days")
        return f"{f['reviewer']} can read {f['owner']}'s space for {days} days."
    raise Refused("unknown action")


def catalog(conn, key: str = "") -> dict:
    registry.load_plugins()
    rows = conn.execute("SELECT strategy_key, name, rule_version, status FROM app.strategy_catalog ORDER BY name").fetchall()
    users_of = dict(conn.execute("SELECT strategy_key, count(DISTINCT user_id) FROM usr.strategy_versions GROUP BY 1").fetchall())
    listing = [{"key": r[0], "name": r[1], "rule_version": r[2], "status": r[3], "users": users_of.get(r[0], 0),
                "params": len(registry.get(r[0]).param_defs()) if r[0] in registry.keys() else 0} for r in rows]
    chosen = next((s for s in listing if s["key"] == key), listing[0] if listing else None)
    detail = None
    if chosen and chosen["key"] in registry.keys():
        strategy = registry.get(chosen["key"])
        detail = {**chosen, "horizons": strategy.horizons, "description": strategy.description, "exit_mode": strategy.exit_mode,
                  "code": f"strategies/{strategy.key}/", "defs": strategy.param_defs()}
    return {"listing": listing, "detail": detail}


def data(conn) -> dict:
    loads = conn.execute("SELECT source, upper(timeframe), status, started_at, finished_at, rows_read, rows_loaded FROM market.load_runs "
                         "ORDER BY run_id DESC LIMIT 12").fetchall()
    holidays = conn.execute("SELECT trade_date, holiday_name FROM market.trading_calendar WHERE NOT is_trading AND holiday_name IS NOT NULL "
                            "AND trade_date >= current_date ORDER BY 1 LIMIT 8").fetchall()
    tables = conn.execute(
        "SELECT c.relname, pg_total_relation_size(c.oid), (SELECT min(ts) FROM market.bars_1d) FROM pg_class c "
        "WHERE c.relnamespace = 'market'::regnamespace AND c.relname LIKE 'bars\\_%' AND c.relkind IN ('r', 'p') ORDER BY 1").fetchall()
    store = []
    for name, _size, _ in tables:
        count, first, last = conn.execute(f"SELECT count(*), min(ts), max(ts) FROM market.{name}").fetchone()   # name from pg_class
        try:
            size = conn.execute("SELECT hypertable_size(%s::regclass)", (f"market.{name}",)).fetchone()[0]
        except Exception:
            conn.rollback()
            size = _size
        store.append({"timeframe": name.removeprefix("bars_").upper(), "rows": count, "first": first, "last": last, "size": size or _size})
    return {"loads": [dict(zip(("source", "timeframe", "status", "started", "finished", "read", "loaded"), r)) for r in loads],
            "holidays": holidays, "store": store, "gate": AGENTS, "settings": SETTINGS.get("data", {})}


def llm_page(conn) -> dict:
    host = urlparse(LLM["base_url"]).hostname
    provider = LLM.get("provider", {})
    return {"host": host, "openrouter": llm.uses_openrouter(), "key": masked(LLM_API_KEY), "key_set": bool(LLM_API_KEY),
            "model": LLM["model"], "provider": provider, "budget": LLM_BUDGET, "limits": AGENTS,
            "spent": float(conn.execute("SELECT app.llm_spend_this_month()").fetchone()[0]),
            "embedder": RETRIEVAL.get("embedding_model", "all-MiniLM-L6-v2"), "top_k": RETRIEVAL.get("k"),
            "constants": {"weights": themis.WEIGHTS, "margin": athena.MARGIN, "beam": metis.BEAM}}


def test_llm(conn, admin: dict) -> str:
    """One very small call to the configured service, to prove the key and the model answer (SET-025)."""
    try:
        reply = llm._chat([{"role": "user", "content": "Reply with the single word: ready"}])
    except llm.LLMFailed as failed:
        _audit(conn, admin["username"], "LLM connection test failed")
        return f"Test failed: {failed}"
    _audit(conn, admin["username"], "LLM connection test passed")
    return f"Test passed: {LLM['model']} answered via {reply.provider} ({reply.prompt_tokens + reply.completion_tokens} tokens)."


def security(conn) -> dict:
    log = conn.execute("SELECT at, actor, event FROM app.audit_log ORDER BY audit_id DESC LIMIT 60").fetchall()
    try:
        commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                                timeout=3).stdout.strip() or "unknown"
    except Exception:
        commit = "unknown"
    disk = shutil.disk_usage(ROOT)
    extensions = dict(conn.execute("SELECT extname, extversion FROM pg_extension").fetchall())
    return {"log": [dict(zip(("at", "actor", "event"), r)) for r in log], "commit": commit,
            "postgres": conn.execute("SHOW server_version").fetchone()[0].split(" ")[0],
            "timescale": extensions.get("timescaledb"), "disk_pct": round(100 * disk.used / disk.total),
            "db_size": conn.execute("SELECT pg_size_pretty(pg_database_size(current_database()))").fetchone()[0],
            "session_hours": auth.SESSION_HOURS, "lock_after": auth.MAX_FAILED_SIGN_INS,
            "sessions": conn.execute("SELECT count(*) FROM app.sessions WHERE expires_at > now()").fetchone()[0]}


def setup(conn) -> list[dict]:
    """The first-run checklist, worked out from what is actually in place (SET-030)."""
    admins = conn.execute("SELECT count(*) FROM app.users WHERE role = 'admin' AND password_hash IS NOT NULL").fetchone()[0]
    stocks, last = conn.execute("SELECT count(DISTINCT symbol), max(ts) FROM market.bars_1d").fetchone()
    people = dict(conn.execute("SELECT role, count(*) FROM app.users WHERE password_hash IS NOT NULL AND status = 'active' GROUP BY 1").fetchall())
    published = conn.execute("SELECT count(*) FROM app.strategy_catalog WHERE status = 'published'").fetchone()[0]
    return [
        {"name": "Admin account", "ok": admins > 0, "note": f"{admins} admin with a password"},
        {"name": "Market data", "ok": stocks > 0, "note": f"daily bars for {stocks:,} stocks, to {last:%d %b %Y}" if stocks else "no data loaded",
         "extra": "A live data broker is not part of this build; data is loaded from files."},
        {"name": "AI provider", "ok": bool(LLM_API_KEY), "note": f"key {masked(LLM_API_KEY)} in .env · {LLM['model']}"},
        {"name": "Telegram", "ok": None, "note": "not part of this build"},
        {"name": "Users", "ok": people.get("trader", 0) > 0,
         "note": " · ".join(f"{n} {r}" for r, n in sorted(people.items())) or "nobody can sign in yet"},
        {"name": "Review", "ok": published > 0, "note": f"{published} strategy published in the catalog"},
    ]
