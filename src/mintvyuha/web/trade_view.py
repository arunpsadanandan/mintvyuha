"""One pick in full: its life cycle, its day-by-day progress and a price chart (FSD PRT-006).

queries.trade() gives the recorded steps. This adds what makes them readable: where the setup came from, the
stop and target that applied on each day held, the unrealised result at each close, and daily candles with the
levels drawn on them. What a strategy's setup looks like on a chart is the strategy's to say, through its
optional chart_marks(); nothing here knows a particular strategy's fields.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from mintvyuha.data.bars import TABLES
from mintvyuha.strategies import registry

IST = ZoneInfo("Asia/Kolkata")
BEFORE, AFTER = 60, 30          # calendar days of candles shown before the setup and after the exit


def _day(value) -> date | None:
    """The trading day (India time) of a timestamp, a date or a stored timestamp text."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if isinstance(value, datetime):
        return value.astimezone(IST).date() if value.tzinfo else value.date()
    return value


def marks_for(plan: dict) -> dict:
    """The strategy's own description of its setup for a chart: {"area": {label, low, high, from}, "events": [...]}."""
    try:
        strategy = registry.get(plan["strategy_key"])
    except Exception:
        return {}
    describe = getattr(strategy, "chart_marks", None)
    detail = ((plan.get("snapshot") or {}).get("setup") or {}).get("detail") or {}
    try:
        return (describe(detail) or {}) if describe and detail else {}
    except Exception:                       # a plan stored by an older rule version: draw it without the marks
        return {}


def enrich(c, t: dict) -> dict:
    """Add `progress`, `chart`, `peak` and the setup, progress and closing steps to what queries.trade() returned."""
    p, pos = t["plan"], t["position"]
    marks = marks_for(p)
    area = marks.get("area") or None
    sign = 1 if p["direction"] == "long" else -1
    run_end = c.execute("SELECT date_to FROM usr.runs WHERE run_id = %s", (p["run_id"],)).fetchone()[0]
    entry_day, exit_day = (_day(pos["entry_ts"]), _day(pos["exit_ts"])) if pos else (None, None)
    setup_day = min([d for d in (_day(area and area.get("from")), p["session"]) if d])
    last_day = (exit_day + timedelta(days=AFTER)) if exit_day else run_end
    bars = c.execute(
        f"SELECT (ts AT TIME ZONE 'Asia/Kolkata')::date, open::float8, high::float8, low::float8, close::float8, volume "
        f"FROM {TABLES['1D']} WHERE symbol = %s AND ts >= %s AND ts < %s ORDER BY ts",
        (p["symbol"], datetime.combine(setup_day - timedelta(days=BEFORE), datetime.min.time(), IST),
         datetime.combine(last_day + timedelta(days=1), datetime.min.time(), IST))).fetchall()

    moves = []
    if pos:
        moves = [(_day(ts), ts, kind, old, new) for ts, kind, old, new in c.execute(
            "SELECT ts, kind, old_value::float8, new_value::float8 FROM usr.position_events WHERE position_id = %s "
            "ORDER BY ts, event_id", (pos["position_id"],))]
    first_target = next((old for _, _, kind, old, _ in moves if kind == "target_moved"), pos["target"] if pos else p["target"])

    def level(kind: str, start: float, day: date) -> float:
        """The stop or target in force at the end of `day`."""
        for d, _, k, _, new in moves:
            if k == kind and d <= day:
                start = new
        return start

    progress, peak = [], None
    if pos:
        entry, qty, stop0 = pos["entry_price"], pos["qty"], pos["initial_stop"]

        def row(when, event, price, day, result=None):
            stop, target = level("stop_moved", stop0, day), level("target_moved", first_target, day)
            return {"when": when, "event": event, "price": price, "stop": stop, "target": target,
                    "stop_pct": (stop - stop0) / stop0 * 100, "target_pct": (target - first_target) / first_target * 100,
                    "value": result if result is not None else sign * (price - entry) * qty,
                    "pct": sign * (price / entry - 1) * 100,
                    "stop_moved": any(d == day and k == "stop_moved" for d, _, k, _, _ in moves),
                    "target_moved": any(d == day and k == "target_moved" for d, _, k, _, _ in moves)}

        progress.append({**row(pos["entry_ts"], "entry", entry, entry_day), "stop": stop0, "target": first_target,
                         "stop_pct": 0.0, "target_pct": 0.0, "stop_moved": False, "target_moved": False})
        held = [b for b in bars if b[0] >= entry_day and b[0] <= (exit_day or run_end)]
        for day, _, high, low, close, _ in held:
            best = high if sign == 1 else low
            if peak is None or sign * (best - peak["price"]) > 0:
                peak = {"price": best, "day": day, "pct": sign * (best / entry - 1) * 100}
            if day != exit_day:                       # the exit day's row is the exit itself
                progress.append(row(day, "close", close, day))
        if exit_day:
            progress.append(row(pos["exit_ts"], "exit", pos["exit_price"], exit_day, pos["pnl"]))

    steps = [{"ts": None, "day": _day(e.get("at")), "kind": "setup", "title": e["title"], "text": e.get("text", "")}
             for e in marks.get("events") or [] if e.get("at")] + list(t["steps"])
    if pos and peak:
        note = {"ts": None, "day": peak["day"], "kind": "progress", "title": "Progress",
                "text": f"best price while held {peak['price']:,.2f} on {peak['day']:%d %b} ({peak['pct']:+.2f}% from entry) · "
                        f"stop trailed {t['moves']['stop']} time(s) · target expanded {t['moves']['target']} time(s)"}
        at = next((i for i, s in enumerate(steps) if s["kind"] == "exit"), len(steps))
        steps.insert(at, note)
    if pos and exit_day:
        steps.append({"ts": pos["exit_ts"], "kind": "closed", "title": "Closed",
                      "text": f"{(pos['exit_reason'] or 'exit').replace('_', ' ')} at {pos['exit_price']:,.2f} · result "
                              f"{pos['pnl']:+,.0f} after charges ({sign * (pos['exit_price'] / pos['entry_price'] - 1) * 100:+.2f}% · "
                              f"{pos['pnl_r']:+.2f}R)"})

    days = [b[0] for b in bars]
    held_days = [d for d in days if pos and entry_day <= d <= (exit_day or run_end)]
    chart = {
        "dates": [f"{d:%d %b %y}" for d in days],
        "candles": [[o, cl, lo, hi] for _, o, hi, lo, cl, _ in bars],                    # open, close, low, high
        "volume": [int(v or 0) for *_, v in bars],
        "long": sign == 1,
        "area": area and {"label": area.get("label", "Setup"), "low": area["low"], "high": area["high"],
                          "from": _label(days, _day(area.get("from")) or p["session"])},
        "planned": {"entry": p["entry"], "stop": p["stop"], "target": p["target"], "day": _label(days, p["session"])},
        "entry": pos and {"day": _label(days, entry_day), "price": pos["entry_price"]},
        "exit": pos and exit_day and {"day": _label(days, exit_day), "price": pos["exit_price"], "won": (pos["pnl"] or 0) >= 0,
                                      "reason": (pos["exit_reason"] or "exit").replace("_", " ")},
        "stop": [level("stop_moved", pos["initial_stop"], d) if d in held_days else None for d in days] if pos else [],
        "target": [level("target_moved", first_target, d) if d in held_days else None for d in days] if pos else [],
        "moves": [{"day": _label(days, d), "price": new, "kind": "stop" if k == "stop_moved" else "target"} for d, _, k, _, new in moves],
        "peak": peak and {"price": peak["price"], "pct": round(peak["pct"], 2)},
    }
    return {**t, "steps": steps, "progress": progress, "chart": chart if bars else None, "peak": peak,
            "first_target": first_target, "area": area}


def _label(days: list[date], day: date | None) -> str | None:
    """The chart's label for `day`, or for the first charted day after it (a weekend or holiday)."""
    if day is None or not days:
        return None
    return f"{next((d for d in days if d >= day), days[-1]):%d %b %y}"
