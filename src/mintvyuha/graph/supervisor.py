"""Athena's routing as a state graph (FSD AGT-004, AGT-009, AGT-025).

    gate --pass--> argus --same regime--> clio --finding--> metis --candidates--> handover
      \\               \\                     \\                  \\
       +---------------+---------------------+------------------+--> hold

Each node is one agent. After a node, a rule (not a model) reads the shared state and picks the next node.
Any agent can end the run in Hold by raising Hold; the reason is carried in the state.
"""
from __future__ import annotations

from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from mintvyuha.agents.argus import HoldWithRegime, run_argus
from mintvyuha.agents.clio import run_clio
from mintvyuha.agents.gate import run_gate
from mintvyuha.agents.metis import HoldWithTree, run_metis
from mintvyuha.agents.run import AgentRun, Hold


class State(TypedDict, total=False):
    run: Any                 # the AgentRun: limits, trace, tool and model access
    regime: dict             # from Argus
    review: dict             # from Clio: scorecards, the flagged slice and the finding
    advice: dict             # from Metis: the whole tree and the changes that passed the code checks
    hold: str                # set by any node that ends the run in Hold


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
        return {"hold": h.reason, "advice": {"tree": h.tree, "candidates": []}}
    except Hold as h:
        return {"hold": h.reason}


def _route(state: State) -> str:
    """Athena's rule after every agent: a Hold ends the run, anything else moves on."""
    return "hold" if state.get("hold") else "next"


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
    g.add_edge("metis", END)
    return g.compile()


def run_agents(user_id: int, horizon: str, session, source_run_id: int | None) -> dict:
    """One end-of-day review for one user, horizon and session. Returns the stored outcome."""
    run = AgentRun(user_id, horizon, session, source_run_id)
    try:
        state = build_graph().invoke({"run": run})
    except Exception as exc:                               # anything unexpected is a Hold too, marked as failed
        return run.finish("hold", f"the run failed: {type(exc).__name__}: {exc}", failed=True)
    regime = state.get("regime") or {}
    shared = {"regime": regime, **(state.get("review") or {}), **(state.get("advice") or {})}
    if state.get("hold"):
        return run.finish("hold", state["hold"], regime.get("regime"), shared)
    return run.finish("finding", None, regime.get("regime"), shared)
