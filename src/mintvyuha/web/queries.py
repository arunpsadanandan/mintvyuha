"""What the pages read. Every function takes a user_session connection, so it returns only rows that user may see."""
from typing import Any

PAGE = 100          # rows rendered at once (FSD WEB-012)


def runs(c) -> list[dict]:
    rows = c.execute(
        "SELECT run_id, kind, horizon, strategy_key, date_from, date_to, summary FROM usr.runs ORDER BY run_id DESC"
    ).fetchall()
    return [dict(zip(("run_id", "kind", "horizon", "strategy_key", "date_from", "date_to", "summary"), r)) for r in rows]


def holdings(c, run: dict) -> list[dict]:
    """Positions still open at the end of the run, priced at the last daily close on or before its last session."""
    rows = c.execute(
        "SELECT symbol, direction, qty, entry_price::float8, stop::float8, target::float8, sessions_held "
        "FROM usr.positions WHERE run_id = %s AND status = 'open' ORDER BY symbol", (run["run_id"],)).fetchall()
    out = []
    for symbol, direction, qty, entry, stop, target, days in rows:
        closes = c.execute(
            "SELECT close::float8 FROM market.bars_1d WHERE symbol = %s "
            "AND (ts AT TIME ZONE 'Asia/Kolkata')::date <= %s ORDER BY ts DESC LIMIT 2",
            (symbol, run["date_to"])).fetchall()
        ltp = closes[0][0] if closes else entry
        previous = closes[1][0] if len(closes) > 1 else ltp
        sign = 1 if direction == "long" else -1
        out.append({
            "symbol": symbol, "qty": qty, "avg": entry, "ltp": ltp, "invested": qty * entry, "value": qty * ltp,
            "pnl": sign * (ltp - entry) * qty, "pnl_pct": sign * (ltp / entry - 1) * 100,
            "day_pct": (ltp / previous - 1) * 100 if previous else 0.0, "day": sign * (ltp - previous) * qty,
            "stop": stop, "target": target, "days": days, "at_risk": max(0.0, sign * (ltp - stop) * qty),
        })
    out.sort(key=lambda h: h["pnl"], reverse=True)          # default sort: unrealised P&L, highest first
    return out


def holding_tiles(rows: list[dict], run: dict) -> dict[str, Any]:
    value = sum(h["value"] for h in rows)
    equity = float(run["summary"].get("final_equity", 0))
    return {
        "invested": sum(h["invested"] for h in rows), "value": value, "pnl": sum(h["pnl"] for h in rows),
        "day": sum(h["day"] for h in rows), "cash": equity - value, "at_risk": sum(h["at_risk"] for h in rows),
        "up": sum(1 for h in rows if h["pnl"] >= 0), "down": sum(1 for h in rows if h["pnl"] < 0),
    }


def orders(c, run: dict, offset: int = 0) -> tuple[list[dict], int]:
    total = c.execute("SELECT count(*) FROM usr.orders WHERE run_id = %s", (run["run_id"],)).fetchone()[0]
    rows = c.execute(
        "SELECT order_id, ts, symbol, side, order_type, qty, price::float8, fill_price::float8, status, source, note "
        "FROM usr.orders WHERE run_id = %s ORDER BY ts DESC, order_id DESC LIMIT %s OFFSET %s",
        (run["run_id"], PAGE, offset)).fetchall()
    keys = ("order_id", "ts", "symbol", "side", "order_type", "qty", "price", "fill_price", "status", "source", "note")
    return [dict(zip(keys, r)) for r in rows], total


def order_tiles(c, run: dict) -> dict[str, Any]:
    row = c.execute(
        "SELECT count(*), count(*) FILTER (WHERE status = 'filled'), count(*) FILTER (WHERE status = 'open'), "
        "count(*) FILTER (WHERE status = 'rejected'), count(*) FILTER (WHERE status = 'cancelled'), "
        "avg(abs(fill_price - price) / NULLIF(price, 0) * 100) FILTER (WHERE status = 'filled')::float8 "
        "FROM usr.orders WHERE run_id = %s", (run["run_id"],)).fetchone()
    total, filled, open_, rejected, cancelled, slippage = row
    return {"total": total, "filled": filled, "open": open_, "rejected": rejected, "cancelled": cancelled,
            "fill_rate": 100 * filled / total if total else 0.0, "slippage": slippage or 0.0}
