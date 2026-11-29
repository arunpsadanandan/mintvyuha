"""What the pages read. Every function takes a user_session connection, so it returns only rows that user may see."""
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

PAGE = 100          # rows rendered at once (FSD WEB-012)


def runs(c) -> list[dict]:
    rows = c.execute(
        "SELECT run_id, kind, horizon, strategy_key, date_from, date_to, summary, started_at FROM usr.runs ORDER BY run_id DESC"
    ).fetchall()
    return [dict(zip(("run_id", "kind", "horizon", "strategy_key", "date_from", "date_to", "summary", "started_at"), r)) for r in rows]


def holdings(c, run: dict) -> list[dict]:
    """Positions still open at the end of the run, priced at the last daily close on or before its last session."""
    rows = c.execute(
        "SELECT p.symbol, p.direction, p.qty, p.entry_price::float8, p.stop::float8, p.target::float8, p.sessions_held, "
        "ap.label, ap.broker, p.position_id "
        "FROM usr.positions p JOIN usr.accounts a USING (account_id) JOIN usr.account_pairs ap USING (pair_id) "
        "WHERE p.run_id = %s AND p.status = 'open' ORDER BY p.symbol", (run["run_id"],)).fetchall()
    out = []
    for symbol, direction, qty, entry, stop, target, days, account, broker, position_id in rows:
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
            "account": account, "broker": broker, "horizon": run["horizon"], "source": "plan", "position_id": position_id,
            "near_stop": abs(ltp - stop) <= 0.01 * ltp,
        })
    out.sort(key=lambda h: h["pnl"], reverse=True)          # default sort: unrealised P&L, highest first
    return out


HOLDING_SORTS = {"symbol": "symbol", "qty": "qty", "avg": "avg", "ltp": "ltp", "invested": "invested", "value": "value",
                 "pnl": "pnl", "day": "day_pct", "days": "days", "account": "account"}


def filter_holdings(rows: list[dict], q: str = "", account: str = "", broker: str = "", horizon: str = "", pnl: str = "",
                    source: str = "", sort: str = "pnl", direction: str = "desc") -> list[dict]:
    """The filters and sort of the holdings table (PRT-003, PRT-005, WEB-013)."""
    keep = [h for h in rows
            if (not q or q.upper() in h["symbol"].upper()) and (not account or h["account"] == account)
            and (not broker or h["broker"] == broker) and (not horizon or h["horizon"] == horizon)
            and (not source or h["source"] == source)
            and (not pnl or (pnl == "profit") == (h["pnl"] >= 0))]
    keep.sort(key=lambda h: h[HOLDING_SORTS.get(sort, "pnl")], reverse=direction != "asc")
    return keep


def holding_tiles(rows: list[dict], run: dict) -> dict[str, Any]:
    value = sum(h["value"] for h in rows)
    equity = float(run["summary"].get("final_equity", 0))
    invested = sum(h["invested"] for h in rows)
    return {
        "pnl_pct": 100 * sum(h["pnl"] for h in rows) / invested if invested else 0.0,
        "day_pct": 100 * sum(h["day"] for h in rows) / (value - sum(h["day"] for h in rows)) if value else 0.0,
        "risk_pct": 100 * sum(h["at_risk"] for h in rows) / value if value else 0.0,
        "near_stop": sum(1 for h in rows if h["near_stop"]), "accounts": len({h["account"] for h in rows}),
        "invested": sum(h["invested"] for h in rows), "value": value, "pnl": sum(h["pnl"] for h in rows),
        "day": sum(h["day"] for h in rows), "cash": equity - value, "at_risk": sum(h["at_risk"] for h in rows),
        "up": sum(1 for h in rows if h["pnl"] >= 0), "down": sum(1 for h in rows if h["pnl"] < 0),
    }


ORDER_SORTS = {"time": "o.ts", "symbol": "o.symbol", "qty": "o.qty", "price": "o.price", "fill": "o.fill_price",
               "status": "o.status", "id": "o.order_id", "pnl": "pnl"}


def orders(c, run: dict, offset: int = 0, q: str = "", side: str = "", status: str = "", source: str = "", account: str = "",
           sort: str = "time", direction: str = "desc", limit: int | None = PAGE) -> tuple[list[dict], int]:
    """One page of a run's orders with the filters of PRT-021. Sort columns come from a fixed list, never from the request."""
    where, args = ["o.run_id = %s"], [run["run_id"]]
    if q:
        where.append("(o.symbol ILIKE %s OR o.order_id::text = %s)")
        args += [f"%{q}%", q]
    for column, value in (("o.side", side), ("o.status", status), ("o.source", source), ("ap.label", account)):
        if value:
            where.append(f"{column} = %s")
            args.append(value)
    joins = ("FROM usr.orders o LEFT JOIN usr.positions p USING (position_id) "
             "LEFT JOIN usr.runs r ON r.run_id = o.run_id LEFT JOIN usr.accounts a ON a.account_id = COALESCE(p.account_id, r.account_id) "
             "LEFT JOIN usr.account_pairs ap USING (pair_id) WHERE " + " AND ".join(where))
    total = c.execute("SELECT count(*) " + joins, args).fetchone()[0]
    order = f"{ORDER_SORTS.get(sort, 'o.ts')} {'ASC' if direction == 'asc' else 'DESC'} NULLS LAST, o.order_id DESC"
    rows = c.execute(
        "SELECT o.order_id, o.ts, o.symbol, o.side, o.order_type, o.qty, o.price::float8, o.fill_price::float8, o.status, o.source, "
        "o.note, ap.label, ap.broker, o.plan_id, o.position_id, "
        # a trade's result belongs to the order that closed it
        "CASE WHEN o.status = 'filled' AND o.source <> 'plan_entry' AND p.status = 'closed' THEN p.pnl::float8 END AS pnl, "
        "CASE WHEN o.status = 'filled' AND o.source <> 'plan_entry' AND p.status = 'closed' THEN p.pnl_r::float8 END "
        + joins + f" ORDER BY {order}" + (" LIMIT %s OFFSET %s" if limit else ""),
        args + ([limit, offset] if limit else [])).fetchall()
    keys = ("order_id", "ts", "symbol", "side", "order_type", "qty", "price", "fill_price", "status", "source", "note",
            "account", "broker", "plan_id", "position_id", "pnl", "pnl_r")
    return [dict(zip(keys, r)) for r in rows], total


def value_curve(c, run: dict) -> list[float]:
    """Account value at the end of each session with a closed trade: starting capital plus realised results so far."""
    rows = c.execute(
        "SELECT sum(pnl)::float8 FROM usr.positions WHERE run_id = %s AND status = 'closed' "
        "GROUP BY (exit_ts AT TIME ZONE 'Asia/Kolkata')::date ORDER BY (exit_ts AT TIME ZONE 'Asia/Kolkata')::date",
        (run["run_id"],)).fetchall()
    total, out = 0.0, []
    for (pnl,) in rows:
        total += pnl
        out.append(round(total, 2))
    return out


def order_tiles(c, run: dict) -> dict[str, Any]:
    row = c.execute(
        "SELECT count(*), count(*) FILTER (WHERE status = 'filled'), count(*) FILTER (WHERE status = 'open'), "
        "count(*) FILTER (WHERE status = 'rejected'), count(*) FILTER (WHERE status = 'cancelled'), "
        "avg(abs(fill_price - price) / NULLIF(price, 0) * 100) FILTER (WHERE status = 'filled')::float8 "
        "FROM usr.orders WHERE run_id = %s", (run["run_id"],)).fetchone()
    total, filled, open_, rejected, cancelled, slippage = row
    closed, wins, realised, charges, avg_r, best, worst = c.execute(
        "SELECT count(*), count(*) FILTER (WHERE pnl > 0), COALESCE(sum(pnl), 0)::float8, COALESCE(sum(charges), 0)::float8, "
        "COALESCE(avg(pnl_r), 0)::float8, COALESCE(max(pnl), 0)::float8, COALESCE(min(pnl), 0)::float8 "
        "FROM usr.positions WHERE run_id = %s AND status = 'closed'", (run["run_id"],)).fetchone()
    return {"closed": closed, "wins": wins, "realised": realised, "charges": charges, "avg_r": avg_r, "best": best, "worst": worst,
            "win_rate": 100 * wins / closed if closed else 0.0,"total": total, "filled": filled, "open": open_, "rejected": rejected, "cancelled": cancelled,
            "fill_rate": 100 * filled / total if total else 0.0, "slippage": slippage or 0.0}


# ----------------------------------------------------------------------------- AI Deck (FSD section 12.6)
FLOW = ("gate", "argus", "clio", "metis", "themis", "pick", "backtest", "send")      # the order of a review


def _dicts(cur) -> list[dict]:
    names = [d.name for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def waiting_proposals(c) -> int:
    return c.execute("SELECT count(*) FROM usr.proposals WHERE status = 'waiting'").fetchone()[0]


def _hold_label(reason: str | None) -> str:
    """A Hold in three or four words, for the table."""
    r = reason or ""
    for start, label in (("gate:", "gate"), ("Athena: the best change", "margin < 0.10"), ("Athena: no change", "all below 0.5"),
                         ("Themis: the backtest", "backtest refused"), ("Metis:", "no valid change"), ("regime changed", "regime change"),
                         ("Clio", "no finding"), ("no slice", "nothing flagged"), ("the run failed", "failed")):
        if r.startswith(start) or (start == "Clio" and "lio" in r[:6]):
            return f"hold · {label}"
    return "hold"


def agent_runs(c, status: str = "", horizon: str = "", source: str = "") -> list[dict]:
    """Reviews, newest first, with the proposal if one was sent. Reviews that ended in Hold are listed too.
    `source` keeps one kind: "live" (the model answered), "recorded" (a replay) or "scripted" (a test scenario);
    "live" also keeps any review whose proposal is still waiting, so nothing to decide is ever out of sight."""
    rows = _dicts(c.execute(
        "SELECT r.agent_run_id, r.session, r.horizon, r.source_run_id, r.status, r.result, r.reason, r.regime, "
        "r.llm_calls, r.cost_usd::float8 AS cost_usd, r.started_at, r.state->'judged' AS judged, "
        "COALESCE(r.state->'model_source'->>'kind', 'live') AS source, "
        "p.proposal_id, p.variable_id, p.tier, p.current_value::float8 AS current_value, "
        "p.new_value::float8 AS new_value, p.themis_score::float8 AS themis_score, p.margin::float8 AS margin, "
        "p.status AS proposal_status, p.decided_by "
        "FROM usr.agent_runs r LEFT JOIN usr.proposals p USING (agent_run_id) "
        "WHERE %s = '' OR COALESCE(r.state->'model_source'->>'kind', 'live') = %s OR (%s = 'live' AND p.status = 'waiting') "
        "ORDER BY r.agent_run_id DESC LIMIT %s", (source, source, source, PAGE)))
    out = []
    for r in rows:
        judged = r.pop("judged") or []
        best = next((o for o in judged if o["kind"] == "change"), None)
        hold = next((o for o in judged if o["kind"] == "hold"), None)
        if r["proposal_id"] is None and best:                 # a Hold after scoring: show what came closest
            r.update(variable_id=best["variable_id"], current_value=best.get("current"), new_value=best["new_value"],
                     tier=best.get("tier"), themis_score=best["themis_score"],
                     margin=round(best["themis_score"] - hold["themis_score"], 3) if hold else None)
        r["shown"] = ("pending" if r["proposal_status"] == "waiting" else (r["proposal_status"] or "").replace("_", " ")) \
            if r["proposal_id"] else _hold_label(r["reason"]) if r["result"] == "hold" else (r["result"] or r["status"])
        r["bucket"] = r["proposal_status"] or ("hold" if r["result"] == "hold" else "other")
        if (not status or r["bucket"] == status) and (not horizon or r["horizon"] == horizon):
            out.append(r)
    return out


def agent_run(c, agent_run_id: int) -> dict | None:
    rows = _dicts(c.execute(
        "SELECT agent_run_id, session, horizon, source_run_id, status, result, reason, regime, llm_calls, "
        "cost_usd::float8 AS cost_usd, started_at, extract(epoch FROM finished_at - started_at)::float8 AS seconds, state "
        "FROM usr.agent_runs WHERE agent_run_id = %s", (agent_run_id,)))
    return rows[0] if rows else None


def agent_steps(c, agent_run_id: int) -> list[dict]:
    return _dicts(c.execute(
        "SELECT seq, agent, kind, name, input, output, ms, created_at FROM usr.agent_steps WHERE agent_run_id = %s ORDER BY seq",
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
            info = reached.setdefault(stage, {"steps": 0, "ms": 0, "llm": 0, "at": s.get("created_at")})
            info["steps"] += 1
            info["ms"] += s["ms"]
            info["llm"] += s["kind"] == "llm"
    last = max((FLOW.index(k) for k in reached), default=-1)
    held = run["result"] == "hold"
    out = []
    for i, name in enumerate(FLOW):
        state = "todo" if i > last else "stop" if held and i == last else "done"
        out.append({"name": name, "state": state, **reached.get(name, {"steps": 0, "ms": 0, "llm": 0, "at": None})})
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
        "applies_when, revert_when, decided_by, decided_at, comment, applied_value::float8 AS applied_value, memory_record "
        "FROM usr.proposals WHERE agent_run_id = %s", (agent_run_id,)))
    return rows[0] if rows else None


def deck_figures(c, run: dict, steps: list[dict]) -> dict:
    counts = dict(c.execute("SELECT status, count(*) FROM usr.proposals WHERE created_at >= now() - interval '30 days' "
                            "GROUP BY status").fetchall())
    records = next((len(s["output"].get("records", [])) for s in steps if s["name"] == "retrieval"), 0)
    # every review the live model answered, so a scripted or recorded review on screen is not read as "no model used"
    live = c.execute(
        "SELECT count(*), COALESCE(sum(llm_calls), 0), COALESCE(sum(cost_usd), 0)::float8, max(agent_run_id) FROM usr.agent_runs "
        "WHERE COALESCE(state->'model_source'->>'kind', 'live') = 'live' AND llm_calls > 0").fetchone()
    called = [s for s in steps if s["kind"] == "tool"]
    return {"source": ((run["state"] or {}).get("model_source") or {}).get("kind", "live"),
            "tool_calls": len(called), "mcp_calls": sum(1 for s in called if (s["output"] or {}).get("transport") == "mcp"),
            "live_reviews": live[0], "live_calls": live[1], "live_cost": live[2], "latest_live": live[3],"waiting": counts.get("waiting", 0), "approved": counts.get("approved", 0) + counts.get("approved_with_edit", 0),
            "rejected": counts.get("rejected", 0), "llm_calls": run["llm_calls"], "seconds": run["seconds"] or 0,
            "model_seconds": sum(s["ms"] for s in steps if s["kind"] == "llm") / 1000, "records": records,
            "cost": run["cost_usd"], "steps": len(steps),
            "rounds": (run["state"] or {}).get("rounds") or (1 if (run["state"] or {}).get("judged") else 0),
            "sent_back": len(((run["state"] or {}).get("first_round") or {}).get("feedback") or []),
            "refused": sum(1 for o in (run["state"] or {}).get("judged") or [] if o["kind"] == "change" and o["status"] == "pruned"),
            "dropped": sum(n.get("ids_dropped", 0) for n in ((run["state"] or {}).get("tree") or {}).get("nodes") or [])}


def _short(text, limit: int = 76) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _step(steps: list[dict], agent: str, name: str) -> dict | None:
    return next((s for s in steps if s["agent"] == agent and s["name"] == name), None)


def _answer(step: dict) -> dict:
    """The JSON object inside a model's stored answer, or {} when it could not be read."""
    import json
    import re
    match = re.search(r"\{.*\}", (step.get("output") or {}).get("text") or "", re.DOTALL)
    try:
        return json.loads(match.group(0)) if match else {}
    except ValueError:
        return {}


def talk(run: dict, steps: list[dict], proposal: dict | None, limits: dict) -> dict:
    """What each node of the flow shows, worked out from the stored steps. No values are made up: a node the
    review did not reach is marked `off`, and the node it stopped at is marked `stop`."""
    state = run["state"] or {}
    stages = {f["name"]: f for f in flow(steps, run)}

    def node(stage: str, **extra) -> dict:
        f = stages[stage]
        return {"state": {"todo": "off"}.get(f["state"], f["state"]), "seconds": f["ms"] / 1000, "steps": f["steps"],
                "at": f["at"], **extra}

    # Gate
    gate_step = _step(steps, "gate", "change-control checks")
    facts, verdict = (gate_step["input"], gate_step["output"]) if gate_step else ({}, {})
    ok = lambda good: " ✓" if good else " ✗"
    gate = node("gate", kv=[] if not gate_step else [
        ("Data load", f"{facts['stocks_today']:,} / {facts['stocks_before']:,}", None),
        ("Cooldown", "clear ✓" if facts["days_since_change"] is None or facts["days_since_change"] >= limits["cooldown_days"]
         else f"{facts['days_since_change']} days ✗", None),
        ("Closed trades", f"{facts['closed_trades']} ≥ {limits['min_trades']}" + ok(facts["closed_trades"] >= limits["min_trades"]), None),
        ("Sessions traded", f"{facts['sessions_traded']} ≥ {limits['min_sessions']}" + ok(facts["sessions_traded"] >= limits["min_sessions"]), None),
        ("Budget", "within caps ✓" if facts["budget_ok"] else "cap reached ✗", None),
        ("Result", "continue" if verdict.get("passed") else "hold", None)])

    # Argus
    regime = state.get("regime") or {}
    m = regime.get("measures") or {}
    argus = node("argus", summary=regime.get("summary"), kv=[] if not regime else [
        ("Regime", regime["regime"].replace("_", " "), None),
        ("20-day move", f"{m.get('move_20d_pct', 0):+.1f}%", None),
        ("Volatility 10d / 60d", f"{m.get('vol_10d', 0):.2f}% / {m.get('vol_60d', 0):.2f}%", None),
        ("Level vs 20d · 50d", f"{m.get('level', 0):.1f} · {m.get('sma_20', 0):.1f} · {m.get('sma_50', 0):.1f}", None)],
        tool=f"▸ market_index(days=120) → {m.get('sessions_used', 0)} sessions" if m else None)

    # Clio: the Thought / Action / Observation lines
    lines = []
    for s in steps:
        if s["agent"] != "clio" or s["kind"] != "llm":
            continue
        a = _answer(s)
        if a.get("thought"):
            lines.append(("t", "Thought", _short(a["thought"], 130)))
        if a.get("action"):
            args = ", ".join(f"{k}={v}" for k, v in (a["action"].get("args") or {}).items())
            lines.append(("a", "Action", _short(f"{a['action'].get('tool')}({args})", 110)))
            after = next((x for x in steps if x["seq"] > s["seq"] and x["agent"] == "clio" and x["kind"] == "tool"), None)
            if after:
                out = after["output"] or {}
                seen = out.get("data", out.get("error", {}))
                brief = seen.get("summary") or {k: (len(v) if isinstance(v, list) else v) for k, v in seen.items()
                                                if k in ("trades", "bars", "scorecards", "code", "message", "close", "atr_14")}
                lines.append(("o", "Observe", _short(brief, 120)))
        if (a.get("finding") or {}).get("pattern"):
            lines.append(("t", "Finding", _short(f"{a['finding']['pattern']}: {a['finding'].get('summary', '')}", 150)))
    flagged, finding = state.get("flagged") or {}, state.get("finding") or {}
    clio = node("clio", lines=lines, finding=finding, chips=[] if not flagged else [
        f"{flagged['time_window'].replace('_', ' ')} slice", f"{flagged['trades']} trades", f"{flagged['expectancy_r']:+.2f}R",
        f"{flagged['win_rate_pct']:.0f}% wins"])

    # Metis
    nodes = (state.get("tree") or {}).get("nodes") or []
    diagnoses = [n for n in nodes if n["level"] == 1]
    kept = [n for n in diagnoses if n["status"] == "kept"]
    candidates = state.get("candidates") or []
    best = candidates[0] if candidates else None
    cited = sorted({i for n in nodes for i in n.get("evidence", [])})
    metis = node("metis", cited=cited, best=best, kv=[] if not diagnoses else [
        ("Diagnoses", f"{len(diagnoses)} → beam {len(kept)}", None),
        ("Changes", f"{sum(1 for n in nodes if n['level'] == 2 and n.get('kind') == 'change')} proposed · {len(candidates)} pass checks", None),
        ("Best leaf", f"{best['variable_id'].split('.')[-1]} {best['current']:g} → {best['new_value']:g}" if best else "Hold only", "acc"),
        ("Condition", _short(best["applies_when"], 34) if best else "—", None)])

    # Themis
    judged = state.get("judged") or []
    hold = next((o for o in judged if o["kind"] == "hold"), None)
    changes = [o for o in judged if o["kind"] == "change"]
    backtest = state.get("backtest")
    rows = [(o["variable_id"].split(".")[-1] + f" → {o['new_value']:g}",
             f"{o['themis_score']:.3f}" + (" ✗" if o["status"] == "pruned" else ""), "down" if o["status"] == "pruned" else None)
            for o in changes[:3]]
    if hold:
        rows.append(("Hold", f"{hold['themis_score']:.3f}", None))
    if backtest:
        held = backtest["comparison"]["held_out"]
        if held["baseline"]["expectancy_r"] is not None and held["variant"]["expectancy_r"] is not None:
            rows.append(("Held-out", f"{held['baseline']['expectancy_r']:+.2f}R → {held['variant']['expectancy_r']:+.2f}R",
                         "up" if (held["change_r"] or 0) > 0 else "down"))
        rows.append(("Backtest", "passed ✓" if backtest["passed"] else "refused ✗", None if backtest["passed"] else "down"))
    themis = node("themis", kv=rows, refused=sum(1 for o in changes if o["status"] == "pruned"), offered=len(changes))
    if stages["backtest"]["state"] == "stop":
        themis["state"] = "stop"

    # The margin rule and Athena
    top = next((o for o in changes if o["status"] == "kept"), None)
    margin = proposal["margin"] if proposal else (round(top["themis_score"] - hold["themis_score"], 3) if top and hold else None)
    picked = stages["pick"]["state"] != "todo"
    rule = {"state": "off" if not picked else "stop" if stages["pick"]["state"] == "stop" else "done", "margin": margin,
            "score": top["themis_score"] if top else None, "yes": bool(proposal) or stages["backtest"]["state"] != "todo"}
    athena = node("send", kv=[] if not proposal else [
        ("Rule", "top surviving leaf", None), ("Margin vs Hold", f"{proposal['margin']:+.3f}", "up"),
        ("Re-validated", "checks pass ✓", None), ("Route", f"your decision · {proposal['tier']}", None)])
    if not proposal and picked and stages["backtest"]["state"] == "todo":
        athena = {"state": "stop", "seconds": stages["pick"]["ms"] / 1000, "steps": stages["pick"]["steps"],
                  "at": stages["pick"]["at"], "kv": [
            ("Rule", "top surviving leaf", None), ("Margin vs Hold", f"{margin:+.3f}" if margin is not None else "—", "down"),
            ("Needed", "+0.100", None), ("Route", "Hold", None)]}

    human = {"state": "off" if not proposal else "done", "kv": [] if not proposal else [
        ("Status", "pending" if proposal["status"] == "waiting" else proposal["status"].replace("_", " "),
         "amb" if proposal["status"] == "waiting" else None),
        ("Approver", proposal["decided_by"] or "admin / trader", None),
        ("On approve", "new version of your values", None),
        ("Applies to", "plans made afterwards", None)]}
    return {"gate": gate, "argus": argus, "clio": clio, "metis": metis, "themis": themis, "rule": rule, "athena": athena,
            "human": human, "hold": run["result"] == "hold"}


def parameters(state: dict, registry: dict, proposal: dict | None, horizon: str) -> list[dict]:
    """One row per value the review considered: now, proposed, range and step, and what the code checks said."""
    scores = {(o.get("variable_id"), o.get("new_value")): o for o in state.get("judged") or [] if o["kind"] == "change"}
    rows, seen = [], set()
    for n in (state.get("tree") or {}).get("nodes") or []:
        if n["level"] != 2 or n.get("kind") != "change" or (n["variable_id"], n["new_value"]) in seen:
            continue
        seen.add((n["variable_id"], n["new_value"]))
        v = registry.get(n["variable_id"])
        scored = scores.get((n["variable_id"], n["new_value"]))
        picked = bool(proposal and proposal["variable_id"] == n["variable_id"] and proposal["new_value"] == n["new_value"])
        if n["status"] == "pruned":
            why = n["reason"].lower()
            short = next((label for word, label in (("larger than", "step"), ("step", "step"), ("range", "range"), ("between", "range"),
                                                    ("lock", "tier"), ("tier", "tier"), ("evidence", "citations"), ("cit", "citations"),
                                                    ("registry", "registry"), ("no variable", "registry")) if word in why), "check")
            check = ("r", "✗ " + short, n["reason"])
        elif scored and scored["status"] == "pruned":
            check = ("r", "✗ Themis " + f"{scored['themis_score']:.2f}", scored.get("reason") or "scored below 0.5 by Themis")
        else:
            check = ("g", "✓ sent" if picked else "✓", "passed every code check")
        rows.append({"variable_id": n["variable_id"], "now": v.current if v else n.get("current"), "new": n["new_value"],
                     "low": v.low if v else None, "high": v.high if v else None, "step": v.max_step if v else None,
                     "tier": v.tier if v else None, "check": check, "picked": picked,
                     "themis": scored["themis_score"] if scored else None})
    touched = {r["variable_id"] for r in rows}
    for v in sorted(registry.values(), key=lambda v: (v.tier == "LOCK", v.id)):      # the rest: what else could be changed
        if v.id in touched or v.horizon != horizon or not isinstance(v.current, (int, float)) or isinstance(v.current, bool):
            continue
        rows.append({"variable_id": v.id, "now": v.current, "new": None, "low": v.low, "high": v.high, "step": v.max_step,
                     "tier": v.tier, "check": ("", "lock" if v.tier == "LOCK" else "—", "not proposed in this review"),
                     "picked": False, "themis": None})
    return rows


def tree_layout(diagnoses: list[dict], proposal: dict | None) -> dict:
    """Grid rows for the tree drawing: each diagnosis spans the rows of its leaves."""
    row, out = 1, []
    for i, d in enumerate(diagnoses, start=1):
        leaves = d["children"] or []
        span = max(1, len(leaves))
        out.append({**d, "id": f"d{i}", "row": row, "span": span, "leaves": [
            {**n, "id": f"d{i}c{j}", "row": row + j,
             "picked": bool(proposal and n.get("variable_id") == proposal["variable_id"] and n.get("new_value") == proposal["new_value"])}
            for j, n in enumerate(leaves)]})
        row += span
    return {"diagnoses": out, "rows": max(1, row - 1)}


# ----------------------------------------------------------------------------- picks and one trade's life cycle
def pick_sessions(c, run: dict) -> list:
    return [r[0] for r in c.execute("SELECT DISTINCT session FROM usr.plans WHERE run_id = %s ORDER BY 1 DESC", (run["run_id"],))]


def picks(c, run: dict, session=None, strategy: str = "", status: str = "", q: str = "", offset: int = 0) -> tuple[list[dict], int, dict]:
    """The stocks each strategy picked for a session of the run, with what became of each (PLN-060). Returns the
    page of rows, the number that match, and the count per status for the session."""
    where, args = ["pl.run_id = %s"], [run["run_id"]]
    if session:
        where.append("pl.session = %s")
        args.append(session)
    counts = dict(c.execute(f"SELECT pl.status, count(*) FROM usr.plans pl WHERE {' AND '.join(where)} GROUP BY 1", args).fetchall())
    for column, value in (("pl.strategy_key", strategy), ("pl.status", status)):
        if value:
            where.append(f"{column} = %s")
            args.append(value)
    if q:
        where.append("pl.symbol ILIKE %s")
        args.append(f"%{q}%")
    total = c.execute(f"SELECT count(*) FROM usr.plans pl WHERE {' AND '.join(where)}", args).fetchone()[0]
    rows = c.execute(
        "SELECT pl.plan_id, pl.session, pl.rank, pl.symbol, pl.strategy_key, pl.horizon, pl.direction, pl.entry::float8, pl.stop::float8, "
        "pl.target::float8, pl.qty, pl.risk_per_share::float8, pl.score::float8, pl.status, pl.status_reason, "
        "po.position_id, po.entry_ts, po.exit_ts, po.exit_reason, po.pnl::float8, po.pnl_r::float8, po.status "
        f"FROM usr.plans pl LEFT JOIN usr.positions po USING (plan_id) WHERE {' AND '.join(where)} "
        "ORDER BY pl.session DESC, (pl.status = 'entered') DESC, pl.rank NULLS LAST, pl.symbol LIMIT %s OFFSET %s",
        args + [PAGE, offset]).fetchall()
    keys = ("plan_id", "session", "rank", "symbol", "strategy_key", "horizon", "direction", "entry", "stop", "target", "qty",
            "risk", "score", "status", "reason", "position_id", "entry_ts", "exit_ts", "exit_reason", "pnl", "pnl_r", "position_status")
    out = [dict(zip(keys, r)) for r in rows]
    for r in out:
        r["rr"] = abs(r["target"] - r["entry"]) / r["risk"] if r["risk"] else None
    return out, total, counts


def trade(c, plan_id: int | None = None, position_id: int | None = None) -> dict | None:
    """Everything recorded about one pick, in time order: planned, ordered, entered, each stop and target move, exit."""
    if plan_id is None and position_id is not None:
        row = c.execute("SELECT plan_id FROM usr.positions WHERE position_id = %s", (position_id,)).fetchone()
        plan_id = row[0] if row else None
    if plan_id is None:
        return None
    plan = c.execute(
        "SELECT plan_id, run_id, session, horizon, strategy_key, symbol, direction, entry::float8, stop::float8, target::float8, qty, "
        "risk_per_share::float8, score::float8, rank, status, status_reason, snapshot FROM usr.plans WHERE plan_id = %s", (plan_id,)).fetchone()
    if plan is None:
        return None
    p = dict(zip(("plan_id", "run_id", "session", "horizon", "strategy_key", "symbol", "direction", "entry", "stop", "target", "qty",
                  "risk", "score", "rank", "status", "reason", "snapshot"), plan))
    pos = c.execute(
        "SELECT position_id, qty, entry_price::float8, entry_ts, initial_stop::float8, stop::float8, target::float8, "
        "risk_per_share::float8, sessions_held, status, exit_price::float8, exit_ts, exit_reason, charges::float8, pnl::float8, "
        "pnl_r::float8 FROM usr.positions WHERE plan_id = %s", (plan_id,)).fetchone()
    position = dict(zip(("position_id", "qty", "entry_price", "entry_ts", "initial_stop", "stop", "target", "risk", "days", "status",
                         "exit_price", "exit_ts", "exit_reason", "charges", "pnl", "pnl_r"), pos)) if pos else None
    steps = [{"ts": None, "day": p["session"], "kind": "plan", "title": "Planned",
              "text": f"{p['strategy_key']} ranked it {p['rank'] if p['rank'] is not None else '—'} for {p['session']:%d %b}: "
                      f"{p['direction']} {p['qty']} at {p['entry']:,.2f}, stop {p['stop']:,.2f}, target {p['target']:,.2f}"
                      + (f", score {p['score']:g}" if p["score"] is not None else "")}]
    for ts, side, kind, qty, price, fill, status, source, note in c.execute(
            "SELECT ts, side, order_type, qty, price::float8, fill_price::float8, status, source, note FROM usr.orders "
            "WHERE plan_id = %s OR position_id = %s ORDER BY ts, order_id", (plan_id, position["position_id"] if position else None)):
        entry = source == "plan_entry"
        title = {"filled": "Entered" if entry else "Exit filled", "rejected": "Entry refused" if entry else "Order refused",
                 "cancelled": "Entry cancelled" if entry else "Order cancelled", "open": "Order open"}.get(status, status)
        steps.append({"ts": ts, "kind": "entry" if entry and status == "filled" else "exit" if status == "filled" else "refused",
                      "title": title, "text": f"{side} {qty} · {kind.replace('_', '-')} · {source.replace('_', ' ')}"
                                             + (f" · order price {price:,.2f}" if price is not None else "")
                                             + (f" · filled at {fill:,.2f}" if fill is not None else "") + (f" · {note}" if note else "")})
    if position:
        for ts, kind, old, new, reason in c.execute(
                "SELECT ts, kind, old_value::float8, new_value::float8, reason FROM usr.position_events WHERE position_id = %s "
                "ORDER BY ts, event_id", (position["position_id"],)):
            steps.append({"ts": ts, "kind": "stop" if kind == "stop_moved" else "target",
                          "title": "Stop trailed" if kind == "stop_moved" else "Target expanded",
                          "text": f"{old:,.2f} → {new:,.2f}" + (f" · {reason}" if reason else "")})
    if p["status"] != "entered":
        steps.append({"ts": None, "day": p["session"], "kind": "refused", "title": p["status"].replace("_", " ").capitalize(),
                      "text": p["reason"] or "the entry price was not reached in the session"})
    first = steps[0]
    rest = sorted(steps[1:], key=lambda s: (s["ts"] is None, s["ts"] or datetime.max.replace(tzinfo=IST)))
    moves = {"stop": sum(1 for s in steps if s["kind"] == "stop"), "target": sum(1 for s in steps if s["kind"] == "target")}
    facts, checks = _snapshot(p["snapshot"] or {})
    return {"plan": p, "position": position, "steps": [first] + rest, "moves": moves, "facts": facts, "checks": checks}


def _snapshot(snapshot: dict, prefix: str = "") -> tuple[list[tuple[str, Any]], list[dict]]:
    """What a strategy stored with its plan, made flat for a table: single values as (name, value), and any list of
    rule checks ({rule, value, threshold, passed}) on its own. Nothing here knows a particular strategy's fields."""
    facts, checks = [], []
    for key, value in snapshot.items():
        name = f"{prefix}{key}".replace("_", " ")
        if isinstance(value, dict):
            inner, found = _snapshot(value, "" if not prefix and len(snapshot) <= 3 else f"{name} · ")
            facts += inner
            checks += found
        elif isinstance(value, list) and value and all(isinstance(v, dict) and "rule" in v for v in value):
            checks += value
        elif value is not None and not isinstance(value, list):
            facts.append((name, round(value, 4) if isinstance(value, float) else value))
    return facts, checks

