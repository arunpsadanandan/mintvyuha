"""Athena's routing as a state graph (FSD AGT-004, AGT-009, AGT-025).

    gate --> argus --> clio --> metis --> themis --> pick --> backtest --> send (the proposal waits for the user)
      \\        \\         \\         \\   ^      \\         \\          \\
       \\        \\         \\         \\  |       \\         \\          \\
        \\        \\         \\      revise <-------+--------+           \\      (once: round 2)
         +--------+---------+---------+----------+---------+----------+--> hold
    pick and send are Athena's rules; backtest is Themis's test of the picked change.

The Metis and Themis loop (AGT-076): when every change of round 1 is refused, by the code checks, by Themis's
score or by the margin rule, the reasons go back to Metis once. Metis may revise, Themis scores the revised
changes without seeing round 1, and the same pick rule applies. There are at most two rounds. A refusal by the
backtest is final: it is measured, takes minutes, and is not an opinion to argue with.

Each node is one agent. After a node, a rule (not a model) reads the shared state and picks the next node.
Any agent can end the run in Hold by raising Hold; the reason is carried in the state.
"""
from __future__ import annotations

from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from mintvyuha.agents.argus import HoldWithRegime, run_argus
from mintvyuha.agents import athena
from mintvyuha.agents.clio import run_clio
from mintvyuha.agents.gate import run_gate
from mintvyuha.agents.metis import HoldWithTree, revise, run_metis
from mintvyuha.agents.run import AgentRun, Hold
from mintvyuha.agents.themis import HoldWithBacktest, run_themis, test_change


class State(TypedDict, total=False):
    run: Any                 # the AgentRun: limits, trace, tool and model access
    regime: dict             # from Argus
    review: dict             # from Clio: scorecards, the flagged slice and the finding
    advice: dict             # from Metis: the whole tree and the changes that passed the code checks
    judged: list             # from Themis: every option with its score, best first
    picked: dict             # from Athena: the change that beat Hold by the margin
    backtest: dict           # from Themis: the picked change against the run under review
    proposal: dict           # from Athena: the one option sent to the user
    hold: str                # set by any node that ends the run in Hold
    round: int               # 2 once the revision round has started
    first_round: dict        # round 1 as it ended: why it held, the scores, and the feedback sent to Metis


def _gate(state: State) -> dict:
    try:
        run_gate(state["run"])
    except Hold as h:
        return {"hold": h.reason}
    return {}


def _argus(state: State) -> dict:
    try:
        return {"regime": run_argus(state["run"])}
    except HoldWithRegime as h:
        return {"hold": h.reason, "regime": h.regime}
    except Hold as h:
        return {"hold": h.reason}


def _clio(state: State) -> dict:
    try:
        return {"review": run_clio(state["run"], state["regime"])}
    except Hold as h:
        return {"hold": h.reason}


def _metis(state: State) -> dict:
    try:
        return {"advice": run_metis(state["run"], state["regime"], state["review"])}
    except HoldWithTree as h:
        return {"hold": h.reason, "advice": {"tree": h.tree, "candidates": [], **_carried(h)}}
    except Hold as h:
        return {"hold": h.reason}


def _carried(h: HoldWithTree) -> dict:
    return {"context": h.context, "records": h.context["records"]} if h.context else {}


def feedback_for_metis(advice: dict, judged: list) -> list[dict]:
    """Why each change of round 1 was refused, in the code's and the critic's own words."""
    out = [{"variable_id": n["variable_id"], "new_value": n["new_value"], "refused_by": "code checks", "reason": n["reason"]}
           for n in advice["tree"]["nodes"] if n["level"] == 2 and n.get("kind") == "change" and n["status"] == "pruned"]
    hold = next((o for o in judged if o["kind"] == "hold"), None)
    for o in judged:
        if o["kind"] != "change":
            continue
        low = o["status"] == "pruned"
        out.append({"variable_id": o["variable_id"], "new_value": o["new_value"],
                    "refused_by": "the critic's score" if low else "the margin rule", "themis_score": o["themis_score"],
                    "hold_score": hold and hold["themis_score"],
                    "reason": o["reason"] if low else f"did not beat Hold by the {athena.MARGIN} needed",
                    "parts": o["parts"]})
    return out


def _revise(state: State) -> dict:
    """Round 2 starts here: the reasons go back to Metis, once."""
    run, advice, judged = state["run"], state["advice"], state.get("judged") or []
    feedback = feedback_for_metis(advice, judged)
    first = {"hold": state["hold"], "judged": judged, "feedback": feedback}
    run.log("athena", "rule", "feedback to Metis: revision round", {"round_1_ended": state["hold"]}, {"feedback": feedback})
    try:
        return {"round": 2, "first_round": first, "advice": revise(run, advice, feedback), "judged": [], "hold": ""}
    except HoldWithTree as h:
        return {"round": 2, "first_round": first, "judged": [], "hold": h.reason,
                "advice": {"tree": h.tree, "candidates": [], **_carried(h)}}
    except Hold as h:                                          # a limit or the model: round 1's answer stands
        return {"round": 2, "first_round": first, "hold": f"the revision round could not be run ({h.reason})"}


def _themis(state: State) -> dict:
    try:
        return {"judged": run_themis(state["run"], state["regime"], state["review"], state["advice"],
                                     state["advice"]["records"])}
    except Hold as h:
        return {"hold": h.reason}


def _pick(state: State) -> dict:
    try:
        return {"picked": athena.choose(state["run"], state["judged"])}
    except Hold as h:
        return {"hold": h.reason}


def _backtest(state: State) -> dict:
    try:
        return {"backtest": test_change(state["run"], state["picked"])}
    except HoldWithBacktest as h:
        return {"hold": h.reason, "backtest": h.backtest}
    except Hold as h:
        return {"hold": h.reason}


def _send(state: State) -> dict:
    try:
        return {"proposal": athena.send(state["run"], state["regime"], state["picked"], state["advice"]["records"],
                                        state["backtest"])}
    except Hold as h:
        return {"hold": h.reason}


def _route(state: State) -> str:
    """Athena's rule after every agent: a Hold ends the run, anything else moves on."""
    return "hold" if state.get("hold") else "next"


def _route_refused(state: State) -> str:
    """After Metis and after the pick: a Hold in round 1 with refused changes to learn from goes to the revision
    round; any other Hold ends the run."""
    if not state.get("hold"):
        return "next"
    advice = state.get("advice") or {}
    refused = [n for n in (advice.get("tree") or {}).get("nodes") or [] if n["level"] == 2 and n.get("kind") == "change"]
    return "revise" if state.get("round") != 2 and advice.get("context") and refused else "hold"


def build_graph():
    g = StateGraph(State)
    g.add_node("gate", _gate)
    g.add_node("argus", _argus)
    g.add_node("clio", _clio)
    g.add_edge(START, "gate")
    g.add_conditional_edges("gate", _route, {"hold": END, "next": "argus"})
    g.add_conditional_edges("argus", _route, {"hold": END, "next": "clio"})
    g.add_node("metis", _metis)
    g.add_conditional_edges("clio", _route, {"hold": END, "next": "metis"})
    g.add_node("themis", _themis)
    g.add_node("pick", _pick)
    g.add_node("backtest", _backtest)
    g.add_node("send", _send)
    g.add_node("revise", _revise)
    g.add_conditional_edges("metis", _route_refused, {"hold": END, "revise": "revise", "next": "themis"})
    g.add_conditional_edges("revise", _route, {"hold": END, "next": "themis"})
    g.add_conditional_edges("themis", _route, {"hold": END, "next": "pick"})
    g.add_conditional_edges("pick", _route_refused, {"hold": END, "revise": "revise", "next": "backtest"})
    g.add_conditional_edges("backtest", _route, {"hold": END, "next": "send"})
    g.add_edge("send", END)
    return g.compile()


def run_agents(user_id: int, horizon: str, session, source_run_id: int | None) -> dict:
    """One end-of-day review for one user, horizon and session. Returns the stored outcome."""
    run = AgentRun(user_id, horizon, session, source_run_id)
    try:
        state = build_graph().invoke({"run": run})
    except Exception as exc:                               # anything unexpected is a Hold too, marked as failed
        return run.finish("hold", f"the run failed: {type(exc).__name__}: {exc}", failed=True)
    regime = state.get("regime") or {}
    advice = {k: v for k, v in (state.get("advice") or {}).items() if k not in ("records", "context")}
    first, judged = state.get("first_round"), state.get("judged") or []
    if first:            # round 1's changes stay on record beside round 2's, marked as refused in round 1
        judged = [{**o, "round": 2} for o in judged] + [
            {**o, "round": 1, "status": "pruned", "reason": "round 1: " + (o["reason"] or f"did not beat Hold by the {athena.MARGIN} needed")}
            for o in first["judged"] if o["kind"] == "change"]
        if not any(o["kind"] == "hold" for o in judged):       # round 2 was never scored: keep round 1's Hold score
            judged += [o for o in first["judged"] if o["kind"] == "hold"]
    shared = {"regime": regime, **(state.get("review") or {}), **advice, "judged": judged,
              "backtest": state.get("backtest"), "proposal": state.get("proposal"), "rounds": 2 if first else 1,
              **({"first_round": {"hold": first["hold"], "feedback": first["feedback"]}} if first else {})}
    if state.get("hold"):
        reason = state["hold"] + (f"; round 1 ended: {first['hold']}" if first else "")
        return run.finish("hold", reason, regime.get("regime"), shared)
    return run.finish("proposal", None, regime.get("regime"), shared)
