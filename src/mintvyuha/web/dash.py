"""What the Dashboard reads (FSD section 12.2). The user's own figures come through user_session;
the data-completion and job cards read the shared market schema, which every user sees the same."""
from datetime import date

from mintvyuha.web import queries

TIMEFRAMES = ("5M", "15M", "1H", "1D")          # heatmap rows, bottom to top


def _curve(c, run_id: int) -> list[tuple[date, float]]:
    """Realised profit and loss of a run, added up session by session."""
    rows = c.execute(
        "SELECT (exit_ts AT TIME ZONE 'Asia/Kolkata')::date AS d, sum(pnl)::float8 FROM usr.positions "
        "WHERE run_id = %s AND status = 'closed' GROUP BY 1 ORDER BY 1", (run_id,)).fetchall()
    total, out = 0.0, []
    for day, pnl in rows:
        total += pnl
        out.append((day, round(total, 2)))
    return out


def run_figures(c, run: dict) -> dict:
    """One run's result: realised from closed trades, unrealised from what is still open at its last close."""
    closed, wins, realised = c.execute(
        "SELECT count(*), count(*) FILTER (WHERE pnl > 0), COALESCE(sum(pnl), 0)::float8 FROM usr.positions "
        "WHERE run_id = %s AND status = 'closed'", (run["run_id"],)).fetchone()
    open_rows = queries.holdings(c, run)
    capital = c.execute(
        "SELECT p.allocated::float8 FROM usr.runs r JOIN usr.accounts a USING (account_id) JOIN usr.account_pairs p USING (pair_id) "
        "WHERE r.run_id = %s", (run["run_id"],)).fetchone()[0]
    unrealised = sum(h["pnl"] for h in open_rows)
    curve = _curve(c, run["run_id"])
    return {"run_id": run["run_id"], "horizon": run["horizon"], "date_from": run["date_from"], "date_to": run["date_to"],
            "closed": closed, "wins": wins, "open": len(open_rows), "realised": realised, "unrealised": unrealised,
            "total": realised + unrealised, "capital": capital, "pct": 100 * (realised + unrealised) / capital if capital else 0.0,
            "win_rate": 100 * wins / closed if closed else None, "invested": sum(h["invested"] for h in open_rows),
            "value": sum(h["value"] for h in open_rows), "curve": [v for _, v in curve],
            "last_day": curve[-1][1] - (curve[-2][1] if len(curve) > 1 else 0.0) if curve else 0.0,
            "plans": run["summary"].get("plans", {})}


def overview(c, run: dict, all_runs: list[dict]) -> dict:
    """Rows 1 and 2. The selected run fills its own horizon; the other horizon shows its newest run, if it has one."""
    chosen = run_figures(c, run)
    by_horizon = {run["horizon"]: chosen}
    for other in all_runs:                                   # newest first
        if other["horizon"] not in by_horizon:
            by_horizon[other["horizon"]] = run_figures(c, other)
    enabled = [r[0] for r in c.execute("SELECT DISTINCT strategy_key FROM usr.strategy_versions ORDER BY 1").fetchall()]
    catalog = c.execute("SELECT strategy_key, name FROM app.strategy_catalog WHERE status = 'published' ORDER BY 1").fetchall()
    names = dict(catalog)
    proposed, approved, rejected = c.execute(
        "SELECT count(*), count(*) FILTER (WHERE status IN ('approved', 'approved_with_edit')), "
        "count(*) FILTER (WHERE status = 'rejected') FROM usr.proposals WHERE created_at > now() - interval '30 days'").fetchone()
    holds = c.execute("SELECT count(*) FROM usr.agent_runs WHERE result = 'hold' AND started_at > now() - interval '30 days'").fetchone()[0]
    cash = chosen["capital"] + chosen["realised"] - chosen["invested"]
    return {
        "run": chosen, "swing": by_horizon.get("swing"), "intraday": by_horizon.get("intraday"),
        "balance": {"equity": chosen["capital"] + chosen["total"], "allocated": chosen["capital"], "in_use": chosen["invested"],
                    "cash": cash, "curve": [chosen["capital"] + v for v in chosen["curve"]]},
        "strategies": {"active": [names.get(k, k) for k in enabled if k in names],
                       "inactive": [n for k, n in catalog if k not in enabled]},
        "ai": {"proposed": proposed, "approved": approved, "held": holds + rejected,
               "waiting": queries.waiting_proposals(c)},
    }


def accounts(c, figures: dict) -> list[dict]:
    """Linked accounts with their paper mirror: balance, allocated and in use. A run's figures apply to its own account."""
    rows = c.execute(
        "SELECT p.label, p.broker, p.horizon, p.allocated::float8, p.mode, a.account_id, a.cash::float8 "
        "FROM usr.account_pairs p JOIN usr.accounts a USING (pair_id) WHERE a.kind = 'paper' ORDER BY p.pair_id").fetchall()
    used = c.execute("SELECT account_id FROM usr.runs WHERE run_id = %s", (figures["run_id"],)).fetchone()[0]
    out = []
    for label, broker, horizon, allocated, mode, account_id, cash in rows:
        mine = account_id == used
        out.append({"label": label, "broker": broker, "horizon": horizon, "mode": mode, "allocated": allocated,
                    "balance": allocated + figures["total"] if mine else (cash if cash is not None else allocated),
                    "used": figures["invested"] if mine else 0.0})
    return out


def completion(c, until: date | None = None, sessions: int = 10) -> dict:
    """Share of expected bars stored, per timeframe, for the last sessions up to `until` (DSH-003). With a run
    selected the window ends on the run's last session, like the rest of the page (WEB-020)."""
    days = [r[0] for r in c.execute(
        "SELECT DISTINCT (ts AT TIME ZONE 'Asia/Kolkata')::date FROM market.bars_1d "
        "WHERE (ts AT TIME ZONE 'Asia/Kolkata')::date <= COALESCE(%s, 'infinity'::date) ORDER BY 1 DESC LIMIT %s",
        (until, sessions)).fetchall()][::-1]
    if not days:
        return {"days": [], "rows": [], "cells": [], "until": ""}
    cells = {}
    for tf, day, expected, loaded, fixed, dropped, partial in c.execute(
            "SELECT timeframe, trade_date, sum(expected), sum(loaded), sum(fixed), sum(dropped), count(*) FILTER (WHERE status IN ('partial', 'missing')) "
            "FROM market.quality_daily WHERE trade_date >= %s GROUP BY 1, 2", (days[0],)).fetchall():
        cells[(tf, day)] = {"pct": round(100 * min(expected, loaded + fixed) / expected, 1) if expected else None,
                            "note": f"{loaded:,} of {expected:,} bars stored · {dropped:,} dropped in cleaning · {fixed:,} repaired · "
                                    f"{partial} stocks short"}
    # Expected daily bars: the stocks that traded at all in the month up to the window's end. The whole
    # instrument list would also count stocks that no longer trade.
    listed = c.execute(
        "SELECT count(DISTINCT symbol) FROM market.bars_1d WHERE ts >= %s::date - 30 AND ts < %s::date + 1",
        (days[-1], days[-1])).fetchone()[0]
    for day, count in c.execute(
            "SELECT (ts AT TIME ZONE 'Asia/Kolkata')::date, count(*) FROM market.bars_1d "
            "WHERE (ts AT TIME ZONE 'Asia/Kolkata')::date >= %s GROUP BY 1", (days[0],)).fetchall():
        cells[("1D", day)] = {"pct": round(100 * min(count, listed) / listed, 1) if listed else None,
                              "note": f"daily bars for {count:,} of the {listed:,} stocks that traded in the month before"}
    rows = [tf for tf in TIMEFRAMES if any((tf, d) in cells for d in days)]
    return {"days": [d.strftime("%d %b") if i == 0 or d.day < days[i - 1].day else d.strftime("%d") for i, d in enumerate(days)],
            "rows": rows, "until": days[-1].strftime("%-d %b"),
            "cells": [[x, y, cells.get((tf, d), {}).get("pct"), cells.get((tf, d), {}).get("note", "no record for this day")]
                      for y, tf in enumerate(rows) for x, d in enumerate(days)]}


def job_days(c) -> list[date]:
    """Days on which something ran: a data load, a backtest or an agent review. Newest first."""
    return [r[0] for r in c.execute(
        "SELECT d FROM (SELECT (started_at AT TIME ZONE 'Asia/Kolkata')::date AS d FROM market.load_runs "
        "UNION SELECT (finished_at AT TIME ZONE 'Asia/Kolkata')::date FROM usr.runs "
        "UNION SELECT (started_at AT TIME ZONE 'Asia/Kolkata')::date FROM usr.agent_runs) x ORDER BY 1 DESC LIMIT 30").fetchall()]


def jobs(c, day: date) -> dict:
    """What ran on one day, by stage (DSH-006). Only recorded work is shown as done; nothing is assumed."""
    def job(label: str, state: str, at=None, note: str = "") -> dict:
        return {"label": label, "state": state, "at": at, "note": note}

    loads = {}
    for tf, status, started, finished, read, loaded in c.execute(
            "SELECT upper(timeframe), status, started_at, finished_at, rows_read, rows_loaded FROM market.load_runs "
            "WHERE (started_at AT TIME ZONE 'Asia/Kolkata')::date = %s ORDER BY run_id", (day,)).fetchall():
        share = 100 * loaded / read if read else None
        state = "run" if status == "running" else "warn" if status != "done" or (share is not None and share < 98) else "done"
        loads[tf] = job(tf if share is None or state == "done" else f"{tf} {share:.0f}%", state, started,
                        f"{loaded or 0:,} of {read or 0:,} rows stored · {status}")
    data = [loads.get(tf, job(tf, "wait", note="no load recorded on this day")) for tf in ("1D", "1H", "15M", "5M")]
    plans = []
    for horizon in ("swing", "intraday"):
        rows = c.execute(
            "SELECT run_id, kind, status, finished_at FROM usr.runs WHERE horizon = %s "
            "AND (finished_at AT TIME ZONE 'Asia/Kolkata')::date = %s ORDER BY run_id", (horizon, day)).fetchall()
        if rows:
            failed = any(r[2] == "failed" for r in rows)
            plans.append(job(f"{horizon.capitalize()} ×{len(rows)}" if len(rows) > 1 else horizon.capitalize(),
                             "warn" if failed else "done", rows[-1][3],
                             ", ".join(f"{r[1]} {r[0]} {r[2]}" for r in rows)))
        else:
            plans.append(job(horizon.capitalize(), "wait", note="no run recorded on this day"))
    reviews = c.execute(
        "SELECT count(*), count(*) FILTER (WHERE status = 'running'), count(*) FILTER (WHERE result = 'proposal'), max(started_at) "
        "FROM usr.agent_runs WHERE (started_at AT TIME ZONE 'Asia/Kolkata')::date = %s", (day,)).fetchone()
    agents = job(f"Agent reviews ×{reviews[0]} → {reviews[2]} for approval", "run" if reviews[1] else "done", reviews[3]) \
        if reviews[0] else job("Agent reviews → approvals", "wait", note="no review recorded on this day")
    return {"data": data, "plans": plans, "agents": agents, "gate_ok": all(j["state"] == "done" for j in data)}
