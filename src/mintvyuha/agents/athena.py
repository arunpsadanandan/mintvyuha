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


def decision_text(c: dict, regime: str, margin: float) -> str:
    """The text shown to the user, built from a fixed template (AGT-092)."""
    return (f"Change {c['variable_id']} from {c['current']:g} to {c['new_value']:g} (allowed {c['low']:g} to {c['high']:g}, "
            f"largest step {c['max_step']:g}, tier {c['tier']}). "
            f"Applies: {_sentence(c['applies_when'])} Revert when: {_sentence(c['revert_when'])} "
            f"Why: {_sentence(c['claim'])} Evidence: {', '.join(c['evidence'])}. "
            f"Market regime at the time: {regime}. Themis score {c['themis_score']}, {margin} above Hold. "
            f"It applies to plans made after you approve it; open trades are not changed.")


def run_athena(run: AgentRun, regime: dict, judged: list[dict], records: dict[str, dict]) -> dict:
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
    proposal = {
        "variable_id": best["variable_id"], "owner": variable.owner, "current_value": variable.current,
        "new_value": best["new_value"], "low": variable.low, "high": variable.high, "max_step": variable.max_step,
        "tier": variable.tier, "themis_score": best["themis_score"], "hold_score": hold["themis_score"], "margin": margin,
        "applies_when": best["applies_when"], "revert_when": best["revert_when"],
        "decision_text": decision_text(best, regime["regime"], margin),
        "evidence": {"records": [records[i] for i in best["evidence"] if i in records], "parts": best["parts"],
                     "hold_parts": hold["parts"], "diagnosis": best["diagnosis"]},
    }
    stored = run.need("athena", "proposal_write", proposal)
    return {**proposal, "proposal_id": stored["proposal_id"], "status": "waiting"}
