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


# ----------------------------------------------------------------------------- AI Deck (FSD section 12.6)
FLOW = ("gate", "argus", "clio", "metis", "themis", "pick", "backtest", "send")      # the order of a review


def _dicts(cur) -> list[dict]:
    names = [d.name for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def waiting_proposals(c) -> int:
    return c.execute("SELECT count(*) FROM usr.proposals WHERE status = 'waiting'").fetchone()[0]


def agent_runs(c) -> list[dict]:
    """Every review, newest first, with its proposal if it sent one. Reviews that ended in Hold are listed too."""
    return _dicts(c.execute(
        "SELECT r.agent_run_id, r.session, r.horizon, r.source_run_id, r.status, r.result, r.reason, r.regime, "
        "r.llm_calls, r.cost_usd::float8 AS cost_usd, r.started_at, "
        "extract(epoch FROM r.finished_at - r.started_at)::float8 AS seconds, p.proposal_id, p.variable_id, p.tier, "
        "p.new_value::float8 AS new_value, p.themis_score::float8 AS themis_score, p.margin::float8 AS margin, "
        "p.status AS proposal_status, p.decided_by "
        "FROM usr.agent_runs r LEFT JOIN usr.proposals p USING (agent_run_id) ORDER BY r.agent_run_id DESC LIMIT %s", (PAGE,)))


def agent_run(c, agent_run_id: int) -> dict | None:
    rows = _dicts(c.execute(
        "SELECT agent_run_id, session, horizon, source_run_id, status, result, reason, regime, llm_calls, "
        "cost_usd::float8 AS cost_usd, started_at, extract(epoch FROM finished_at - started_at)::float8 AS seconds, state "
        "FROM usr.agent_runs WHERE agent_run_id = %s", (agent_run_id,)))
    return rows[0] if rows else None


def agent_steps(c, agent_run_id: int) -> list[dict]:
    return _dicts(c.execute(
        "SELECT seq, agent, kind, name, input, output, ms FROM usr.agent_steps WHERE agent_run_id = %s ORDER BY seq",
        (agent_run_id,)))


def flow(steps: list[dict], run: dict) -> list[dict]:
    """Where the review went: each stage as done, the stage it stopped at, or not reached."""
    stage_of = {"gate": "gate", "argus": "argus", "clio": "clio", "metis": "metis"}
    reached: dict[str, dict] = {}
    for s in steps:
        if s["agent"] == "themis":
            stage = "backtest" if "backtest" in s["name"] or s["name"] == "research_finding_write" else "themis"
        elif s["agent"] == "athena":
            stage = "pick" if s["name"] in ("pick by score and margin", "variable_registry") else \
                    "send" if s["name"] == "proposal_write" else None
        else:
            stage = stage_of.get(s["agent"])
        if stage:
            info = reached.setdefault(stage, {"steps": 0, "ms": 0, "llm": 0})
            info["steps"] += 1
            info["ms"] += s["ms"]
            info["llm"] += s["kind"] == "llm"
    last = max((FLOW.index(k) for k in reached), default=-1)
    held = run["result"] == "hold"
    out = []
    for i, name in enumerate(FLOW):
        state = "todo" if i > last else "stop" if held and i == last else "done"
        out.append({"name": name, "state": state, **reached.get(name, {"steps": 0, "ms": 0, "llm": 0})})
    return out


def tree(c, agent_run_id: int, state: dict) -> list[dict]:
    """The tree of a review: diagnoses with their changes under them. Older reviews keep it in the run's state."""
    nodes = _dicts(c.execute(
        "SELECT node_key AS key, parent_key AS parent, level, kind, claim, variable_id, new_value::float8 AS new_value, "
        "evidence, score::float8 AS score, themis_score::float8 AS themis_score, status, reason FROM usr.tree_nodes "
        "WHERE agent_run_id = %s ORDER BY level, node_id", (agent_run_id,)))
    if not nodes:
        for n in (state.get("tree") or {}).get("nodes", []):
            nodes.append({"key": n.get("name") or f"{n.get('diagnosis')}/{n.get('variable_id') or 'hold'}",
                          "parent": None if n["level"] == 1 else n.get("diagnosis"), "level": n["level"],
                          "kind": "diagnosis" if n["level"] == 1 else n["kind"], "claim": n.get("claim"),
                          "variable_id": n.get("variable_id"), "new_value": n.get("new_value"),
                          "evidence": n.get("evidence", []), "score": n.get("score"), "themis_score": None,
                          "status": n["status"], "reason": n.get("reason")})
    diagnoses = [n for n in nodes if n["level"] == 1]
    for d in diagnoses:
        d["children"] = [n for n in nodes if n["level"] == 2 and n["parent"] == d["key"]]
    return diagnoses


def proposal(c, agent_run_id: int) -> dict | None:
    rows = _dicts(c.execute(
        "SELECT proposal_id, variable_id, owner, current_value::float8 AS current_value, new_value::float8 AS new_value, "
        "low::float8 AS low, high::float8 AS high, max_step::float8 AS max_step, tier, themis_score::float8 AS themis_score, "
        "hold_score::float8 AS hold_score, margin::float8 AS margin, decision_text, evidence, backtest, status, "
        "decided_by, decided_at, comment, applied_value::float8 AS applied_value, memory_record "
        "FROM usr.proposals WHERE agent_run_id = %s", (agent_run_id,)))
    return rows[0] if rows else None


def deck_figures(c, run: dict, steps: list[dict]) -> dict:
    counts = dict(c.execute("SELECT status, count(*) FROM usr.proposals WHERE created_at >= now() - interval '30 days' "
                            "GROUP BY status").fetchall())
    records = next((len(s["output"].get("records", [])) for s in steps if s["name"] == "retrieval"), 0)
    return {"waiting": counts.get("waiting", 0), "approved": counts.get("approved", 0) + counts.get("approved_with_edit", 0),
            "rejected": counts.get("rejected", 0), "llm_calls": run["llm_calls"], "seconds": run["seconds"] or 0,
            "model_seconds": sum(s["ms"] for s in steps if s["kind"] == "llm") / 1000, "records": records,
            "cost": run["cost_usd"], "steps": len(steps)}
