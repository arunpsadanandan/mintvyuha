"""Athena's routing as a state graph (FSD AGT-004, AGT-009, AGT-025).

    gate --> argus --> clio --> metis --> themis --> pick --> backtest --> send (the proposal waits for the user)
      \\        \\         \\         \\          \\         \\          \\
       +--------+---------+---------+----------+---------+----------+--> hold
    pick and send are Athena's rules; backtest is Themis's test of the picked change.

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
from mintvyuha.agents.metis import HoldWithTree, run_metis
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
    g.add_conditional_edges("metis", _route, {"hold": END, "next": "themis"})
    g.add_conditional_edges("themis", _route, {"hold": END, "next": "pick"})
    g.add_conditional_edges("pick", _route, {"hold": END, "next": "backtest"})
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
    advice = {k: v for k, v in (state.get("advice") or {}).items() if k != "records"}
    shared = {"regime": regime, **(state.get("review") or {}), **advice, "judged": state.get("judged") or [],
              "backtest": state.get("backtest"), "proposal": state.get("proposal")}
    if state.get("hold"):
        return run.finish("hold", state["hold"], regime.get("regime"), shared)
    return run.finish("proposal", None, regime.get("regime"), shared)
