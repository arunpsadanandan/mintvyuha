"""Metis, the Strategy Advisor: flagged slice -> cited change request or Hold.

Run:
    uv run python -m mintvyuha.agent --mode rag       # with research memory (Run B)
    uv run python -m mintvyuha.agent --mode no_rag    # without memory (Run A)

Principle: the LLM proposes, deterministic code enforces.
  1. plan_retrieval()  code decides WHAT to look up, in a fixed diagnostic order
  2. retrieve()        semantic search over research memory (retriever.py)
  3. ask_llm()         Metis reasons over scorecard + allowed variables + memory
  4. parse()           output must match the ChangeRequest schema
  5. validate()        registry rules decide what survives
"""
from __future__ import annotations

import argparse
import json
import re
from typing import Literal

import yaml
from openai import OpenAI
from pydantic import BaseModel, Field, ValidationError

from mintvyuha.config import LLM, PATHS, require_api_key
from mintvyuha.retriever import Hit, search_memory

SCORECARD_FILE = PATHS["registry"].parent / "scorecard_cp31.yaml"


# ---------------------------------------------------------------- output schema
class ExcludedTrade(BaseModel):
    trade_id: str
    reason: str
    evidence: list[str] = Field(default_factory=list)


class Proposal(BaseModel):
    variable_id: str
    current: float | int | bool | str | list
    proposed: float | int | bool | str | list
    rationale: str
    conditions: str = ""
    evidence: list[str] = Field(default_factory=list)


class Idea(BaseModel):
    variable_id: str
    note: str
    evidence: list[str] = Field(default_factory=list)


class Conflict(BaseModel):
    records: list[str]
    description: str
    handling: str


class ChangeRequest(BaseModel):
    decision: Literal["PROPOSE", "HOLD"]
    summary: str
    excluded_trades: list[ExcludedTrade] = Field(default_factory=list)
    proposals: list[Proposal] = Field(default_factory=list)
    research_items: list[Idea] = Field(default_factory=list)
    rejected_ideas: list[Idea] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)


# ---------------------------------------------------------------- inputs
def load_registry() -> dict[str, dict]:
    data = yaml.safe_load(PATHS["registry"].read_text(encoding="utf-8"))
    return {v["id"]: v for v in data["variables"]}


def load_scorecard() -> dict:
    return yaml.safe_load(SCORECARD_FILE.read_text(encoding="utf-8"))


def candidate_variables(registry: dict, sc: dict) -> list[dict]:
    """Scope filter: only variables that apply to the flagged slice."""
    s = sc["slice"]
    out = []
    for v in registry.values():
        scope = v.get("scope", {})
        if scope.get("strategy") not in (s["strategy"], "all"):
            continue
        if scope.get("horizon") not in (None, s["horizon"]):
            continue
        if v["mutability"] not in ("agent_proposable", "research_only"):
            continue                     # operator-only / immutable never reach the LLM
        out.append(v)
    return out


# ---------------------------------------------------------------- 1-2 retrieval
def plan_retrieval(sc: dict, candidates: list[dict], event_lookup: str = "metadata") -> list[dict]:
    """Fixed diagnostic order: data/execution faults -> events -> findings -> past outcomes.

    event_lookup="semantic": events found by meaning only, top-k (v1; can miss records).
    event_lookup="metadata": events filtered to the symbols of the flagged trades, then
    ranked by meaning (v2; the fix for the recall miss seen in Run B).
    """
    s, regime = sc["slice"], sc["current_regime"]
    event_filters: dict = {"record_type": "market_event"}
    if event_lookup == "metadata":
        symbols = sorted({t["symbol"] for t in sc.get("losing_trades_of_note", [])})
        event_filters.update({"symbols": symbols, "k": len(symbols),
                              "min_similarity": 0.0})   # exact metadata match: keep every hit
    plan = [
        {"step": "1 incidents", "query": "data feed fault stale price phantom zone touch at market open",
         "filters": {"record_type": "incident"}},
        {"step": "2 market events", "query": "quarterly results announcement board meeting gap at the open",
         "filters": event_filters},
        {"step": "3 findings", "query": f"{s['timeframe']} demand zone entries in the opening session "
                                        f"{s['entry_window']} losing money",
         "filters": {"record_type": "research_finding", "strategy": s["strategy"], "regime": regime}},
    ]
    for v in candidates:                                   # 4: what happened last time
        if v["mutability"] in ("agent_proposable", "research_only"):
            plan.append({"step": f"4 outcomes {v['id']}",
                         "query": f"result of changing {v['id']}: {v['rationale']}",
                         "filters": {"record_type": "change_outcome", "variable_id": v["id"], "k": 2}})
    return plan


def retrieve(plan: list[dict]) -> tuple[list[Hit], list[dict]]:
    hits: dict[str, Hit] = {}
    log = []
    for p in plan:
        f = dict(p["filters"])
        res = search_memory(p["query"], **f)
        log.append({"step": p["step"], "query": p["query"], "filters": p["filters"],
                    "hits": [(h.id, h.similarity) for h in res]})
        for h in res:
            hits.setdefault(h.id, h)
    return list(hits.values()), log


# ---------------------------------------------------------------- 3 LLM
SYSTEM = """You are Metis, the Strategy Advisor in MintVyuha, a multi-agent trading assistant.
You review ONE flagged performance slice and return a change request or a Hold.

Rules:
- Diagnose in this order: data/execution faults -> market events -> timing/regime -> thresholds.
- Trades caused by data or execution faults must be excluded before judging the strategy.
- You may only propose variables from ALLOWED VARIABLES, inside their domain and step cap.
  Variables marked research_only go to research_items, never to proposals.
- At most 2 proposals. Every proposal, exclusion and rejected idea must cite record IDs
  from MEMORY in its evidence list. Never invent IDs. If MEMORY is empty, cite nothing.
- If records disagree (e.g. different regimes), list them under conflicts and say how the
  proposal handles it. Do not silently pick one.
- Hold is the default when evidence is weak.
Return ONLY a JSON object with keys: decision ("PROPOSE"|"HOLD"), summary, excluded_trades
[{trade_id, reason, evidence}], proposals [{variable_id, current, proposed, rationale,
conditions, evidence}], research_items [{variable_id, note, evidence}], rejected_ideas
[{variable_id, note, evidence}], conflicts [{records, description, handling}]."""


def build_prompt(sc: dict, candidates: list[dict], hits: list[Hit]) -> str:
    allowed = [{k: v[k] for k in ("id", "group", "kind", "domain", "max_change_per_step",
                                  "mutability", "approval_tier", "rationale")}
               | {"current": v["current"]["value"]} for v in candidates]
    memory = "\n".join(h.cite() for h in hits) if hits else "(no memory available)"
    return (f"FLAGGED SLICE (monitoring scorecard):\n{yaml.safe_dump(sc, sort_keys=False)}\n"
            f"ALLOWED VARIABLES:\n{yaml.safe_dump(allowed, sort_keys=False)}\n"
            f"MEMORY:\n{memory}\n\nReturn the JSON change request.")


def ask_llm(prompt: str) -> str:
    client = OpenAI(base_url=LLM["base_url"], api_key=require_api_key())
    r = client.chat.completions.create(
        model=LLM["model"],
        temperature=LLM.get("temperature", 0.0),
        messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
    )
    return r.choices[0].message.content or ""


# ---------------------------------------------------------------- 4 parse
def parse(raw: str) -> ChangeRequest:
    """Accept plain JSON or JSON wrapped in prose / code fences."""
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        raise ValueError("LLM returned no JSON object")
    return ChangeRequest.model_validate(json.loads(m.group(0)))


# ---------------------------------------------------------------- 5 validate
def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def validate(cr: ChangeRequest, registry: dict, retrieved_ids: set[str]) -> dict:
    """Deterministic gate. Returns accepted proposals and refusals with reasons."""
    accepted, refused, citation_issues = [], [], []

    def check_citations(where: str, ids: list[str]):
        bad = [i for i in ids if i not in retrieved_ids]
        if bad:
            citation_issues.append({"where": where, "unknown_ids": bad})

    for p in cr.proposals:
        reasons = []
        v = registry.get(p.variable_id)
        if v is None:
            reasons.append("variable not in registry")
        else:
            if v["mutability"] == "research_only":
                reasons.append("research_only: needs research, cannot be proposed directly")
            elif v["mutability"] in ("operator_only", "immutable"):
                reasons.append(f"{v['mutability']}: agents may not propose this variable")
            cur, new = _num(v["current"]["value"]), _num(p.proposed)
            dom = v.get("domain", {})
            if cur is not None and new is not None and "min" in dom:
                if not dom["min"] <= new <= dom["max"]:
                    reasons.append(f"outside domain [{dom['min']}, {dom['max']}]")
                if abs(new - cur) > v["max_change_per_step"] + 1e-9:
                    reasons.append(f"change {abs(new - cur):g} exceeds step cap {v['max_change_per_step']}")
                if dom.get("step") and abs(round((new - dom["min"]) / dom["step"]) * dom["step"]
                                           + dom["min"] - new) > 1e-6:
                    reasons.append(f"not on the {dom['step']} grid")
                if abs(new - cur) < 1e-9:
                    reasons.append("no change from current value")
        valid = [i for i in p.evidence if i in retrieved_ids]
        if not valid:
            reasons.append("no valid evidence: cited IDs are missing or not in retrieved memory")
        check_citations(f"proposal {p.variable_id}", p.evidence)
        (refused if reasons else accepted).append({"variable_id": p.variable_id, "current": p.current,
                                                   "proposed": p.proposed, "reasons": reasons})

    for e in cr.excluded_trades:
        check_citations(f"exclusion {e.trade_id}", e.evidence)
    for i in cr.rejected_ideas + cr.research_items:
        check_citations(f"idea {i.variable_id}", i.evidence)

    final = "PROPOSE" if accepted else "HOLD"
    return {"final_decision": final, "accepted": accepted, "refused": refused,
            "citation_issues": citation_issues}


# ---------------------------------------------------------------- run
def run(mode: str = "rag", event_lookup: str = "metadata") -> dict:
    registry, sc = load_registry(), load_scorecard()
    candidates = candidate_variables(registry, sc)
    if mode == "rag":
        hits, log = retrieve(plan_retrieval(sc, candidates, event_lookup))
    else:
        hits, log = [], []
    prompt = build_prompt(sc, candidates, hits)
    raw = ask_llm(prompt)
    try:
        cr = parse(raw)
    except (ValueError, ValidationError, json.JSONDecodeError) as e:
        return {"mode": mode, "error": f"unparseable LLM output: {e}", "raw": raw, "retrieval_log": log}
    report = validate(cr, registry, {h.id for h in hits})
    return {"mode": mode, "event_lookup": event_lookup if mode == "rag" else None,
            "model": LLM["model"], "candidates": [v["id"] for v in candidates],
            "retrieval_log": log, "hits": [{"id": h.id, "similarity": h.similarity} for h in hits],
            "change_request": cr.model_dump(), "validation": report}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Run Metis on the CP 3.1 scorecard")
    ap.add_argument("--mode", choices=["rag", "no_rag"], default="rag")
    ap.add_argument("--events", choices=["metadata", "semantic"], default="metadata",
                    help="how market events are looked up (semantic = v1 behaviour)")
    a = ap.parse_args()
    out = run(a.mode, a.events)
    print(json.dumps(out, indent=2, default=str))
