"""Athena, the Supervisor's final step: pick by rule, re-check in code, and send one option or Hold
(FSD AGT-080 to AGT-083, AGT-090, AGT-092).

No model is involved here. The pick is the highest-scoring change, and it becomes a proposal only if it
beats Hold by the required margin and still passes every registry check.
"""
from __future__ import annotations

from mintvyuha.agents.run import AgentRun, Hold
from mintvyuha.engine.variables import Variable, check_change

MARGIN = 0.10                 # a change must beat Hold by at least this (AGT-081)


def pick(judged: list[dict]) -> tuple[dict | None, dict, float | None, str | None]:
    """(the chosen change or None, the Hold option, margin, the reason for Hold when there is no choice)."""
    hold = next(o for o in judged if o["kind"] == "hold")
    changes = [o for o in judged if o["kind"] == "change" and o["status"] == "kept"]
    if not changes:
        return None, hold, None, "no change scored 0.5 or more with Themis"
    best = changes[0]                                          # judged is already in order, ties settled
    margin = round(best["themis_score"] - hold["themis_score"], 3)
    if margin < MARGIN:
        return None, hold, margin, (f"the best change ({best['variable_id']} to {best['new_value']:g}) scored "
                                    f"{best['themis_score']} against {hold['themis_score']} for Hold: "
                                    f"a margin of {margin}, below the {MARGIN} needed")
    return best, hold, margin, None


def _sentence(text: str) -> str:
    return text.strip().rstrip(".") + "."


def decision_text(c: dict, regime: str, margin: float, backtest: dict | None = None) -> str:
    """The text shown to the user, built from a fixed template (AGT-092)."""
    return (f"Change {c['variable_id']} from {c['current']:g} to {c['new_value']:g} (allowed {c['low']:g} to {c['high']:g}, "
            f"largest step {c['max_step']:g}, tier {c['tier']}). "
            f"Applies: {_sentence(c['applies_when'])} Revert when: {_sentence(c['revert_when'])} "
            f"Why: {_sentence(c['claim'])} Evidence: {', '.join(c['evidence'])}. "
            f"Market regime at the time: {regime}. Themis score {c['themis_score']}, {margin} above Hold. "
            f"{_tested(backtest)}"
            f"It applies to plans made after you approve it; open trades are not changed.")


def _tested(backtest: dict | None) -> str:
    if not backtest:
        return ""
    held = backtest["comparison"]["held_out"]
    return (f"Backtest on held-out trades: {held['baseline']['expectancy_r']:+.2f}R before ({held['baseline']['trades']} trades), "
            f"{held['variant']['expectancy_r']:+.2f}R after ({held['variant']['trades']} trades). ")


def choose(run: AgentRun, judged: list[dict]) -> dict:
    """The pick: best change by score, only if it beats Hold by the margin and still passes the registry checks."""
    best, hold, margin, why_hold = pick(judged)
    run.log("athena", "rule", "pick by score and margin", {"margin_needed": MARGIN},
            {"picked": best and best["option"], "hold_score": hold["themis_score"], "margin": margin, "hold_reason": why_hold})
    if best is None:
        raise Hold(f"Athena: {why_hold}")
    fresh = {v["id"]: Variable(**v) for v in run.need("athena", "variable_registry")["variables"]}
    variable = fresh.get(best["variable_id"])                  # re-validated at the last moment (AGT-082)
    problem = "it is no longer a variable an agent may propose" if variable is None else check_change(variable, best["new_value"])
    if problem:
        raise Hold(f"Athena: the picked change failed the final check: {problem}")
    return {**best, "owner": variable.owner, "current": variable.current, "hold_score": hold["themis_score"],
            "hold_parts": hold["parts"], "margin": margin}


def send(run: AgentRun, regime: dict, picked: dict, records: dict[str, dict], backtest: dict) -> dict:
    """Store the one option for the user, with its evidence and its backtest (AGT-083, AGT-090)."""
    proposal = {
        "variable_id": picked["variable_id"], "owner": picked["owner"], "current_value": picked["current"],
        "new_value": picked["new_value"], "low": picked["low"], "high": picked["high"], "max_step": picked["max_step"],
        "tier": picked["tier"], "themis_score": picked["themis_score"], "hold_score": picked["hold_score"],
        "margin": picked["margin"], "applies_when": picked["applies_when"], "revert_when": picked["revert_when"],
        "decision_text": decision_text(picked, regime["regime"], picked["margin"], backtest),
        "evidence": {"records": [records[i] for i in picked["evidence"] if i in records], "parts": picked["parts"],
                     "hold_parts": picked["hold_parts"], "diagnosis": picked["diagnosis"]},
        "backtest": backtest,
    }
    stored = run.need("athena", "proposal_write", proposal)
    return {**proposal, "proposal_id": stored["proposal_id"], "status": "waiting"}
