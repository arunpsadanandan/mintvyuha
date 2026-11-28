"""Metis, the Strategy Advisor: evidence search, a two-level Tree of Thought, and code checks on every branch
(FSD AGT-060 to AGT-070, KB-007).

What is code and what is the model:
  code    what to look up and in which order, which records were really retrieved, which diagnoses survive,
          and whether a proposed change is allowed (registry, range, step, tier, cited evidence)
  model   the diagnoses (level 1) and the concrete changes for the surviving ones (level 2), each with a
          claim, cited record IDs and a score
The model proposes; code decides what survives. Hold is always a leaf.
"""
from __future__ import annotations

import json
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, Field

from mintvyuha.agents.run import AgentRun, Hold, Points, Text
from mintvyuha.engine.variables import Variable, check_change

BEAM = 2                      # diagnoses kept after level 1
WIDEN_WITHIN = 0.05           # top two this close: keep one more (AGT-064)
MAX_DIAGNOSES = 4
MAX_CHANGES = 3               # per surviving diagnosis
MAX_REVISED = 2               # changes Metis may put forward in the revision round (AGT-076)
ALWAYS = ("regime_shift", "random_variance")      # diagnoses every tree must contain (AGT-061)


def _name(value):
    return value.strip().lower().replace(" ", "_").replace("-", "_") if isinstance(value, str) else value


def _score(value):
    try:
        return min(1.0, max(0.0, float(value)))
    except (TypeError, ValueError):
        return value


Name = Annotated[str, BeforeValidator(_name)]
Score = Annotated[float, BeforeValidator(_score)]


class Diagnosis(BaseModel):
    name: Name
    claim: Text
    evidence: Points = Field(default_factory=list)       # record IDs
    reasoning: Text = ""
    score: Score = 0.0


class Level1(BaseModel):
    diagnoses: list[Diagnosis]


class Change(BaseModel):
    diagnosis: Name
    variable_id: str
    new_value: float
    applies_when: Text = ""
    revert_when: Text = ""
    claim: Text
    evidence: Points = Field(default_factory=list)
    score: Score = 0.0


class Level2(BaseModel):
    changes: list[Change] = Field(default_factory=list)


# ----------------------------------------------------------------------------- retrieval (code decides what to look up)
def retrieval_plan(finding: dict, regime: str, variables: list[dict]) -> list[dict]:
    """One query per diagnostic step, in the fixed order: incidents, market events, findings, then the evidence
    for each candidate variable (KB-007)."""
    strategy = finding["strategy_key"]
    plan = [
        {"step": "1 incidents", "query": "data fault: late or stale prices, trades to exclude before judging",
         "record_type": "incident"},
        {"step": "2 market events", "query": "market-wide event day with losses bunched on one date",
         "record_type": "market_event"},
        {"step": "3 findings", "query": finding["summary"][:300], "record_type": "research_finding",
         "strategy": strategy, "regime": regime},
    ]
    for v in variables:           # everything known about this value, in any regime: its card, past changes, measured tests
        plan.append({"step": f"4 evidence {v['id']}", "query": f"result of changing {v['label']} ({v['id']})",
                     "variable_id": v["id"]})
    return plan


def retrieve(run: AgentRun, plan: list[dict]) -> dict[str, dict]:
    """Run the plan through the memory tool. Returns every record found, by ID."""
    records: dict[str, dict] = {}
    for p in plan:
        args = {k: v for k, v in p.items() if k != "step"}
        for hit in run.need("metis", "research_memory_search", args)["hits"]:
            records.setdefault(hit["id"], hit)
    return records


def cite(records: dict[str, dict]) -> str:
    if not records:
        return "(no records found)"
    return "\n".join(f"[{r['id']}] ({r['type']}, variable={r['variable_id']}, regime={r['regime']}, date={r['date']}, "
                     f"evidence={r['evidence_count']}, {r['scope']}) {r['text']}" for r in records.values())


# ----------------------------------------------------------------------------- the tree (code decides what survives)
def prune_diagnoses(diagnoses: list[Diagnosis], known_ids: set[str]) -> tuple[list[dict], list[dict]]:
    """Level 1: drop invented citations, add the two diagnoses every tree must have, keep the best few."""
    nodes = []
    for d in diagnoses[:MAX_DIAGNOSES]:
        real = [i for i in d.evidence if i in known_ids]
        nodes.append({"level": 1, "name": d.name, "claim": d.claim, "reasoning": d.reasoning, "score": d.score,
                      "evidence": real, "ids_dropped": len(d.evidence) - len(real), "status": "kept", "reason": None})
    for name in ALWAYS:
        if not any(n["name"].startswith(name) for n in nodes):
            nodes.append({"level": 1, "name": name, "claim": "added by code: every tree considers this", "reasoning": "",
                          "score": 0.0, "evidence": [], "ids_dropped": 0, "status": "kept", "reason": None})
    for n in nodes:
        if not n["evidence"] and not n["name"].startswith("random_variance"):
            n["status"], n["reason"] = "pruned", "cites no record that was retrieved"
    alive = sorted([n for n in nodes if n["status"] == "kept"], key=lambda n: -n["score"])
    width = BEAM
    if len(alive) > BEAM and alive[0]["score"] - alive[1]["score"] <= WIDEN_WITHIN:
        width = BEAM + 1                                      # too close to call: look at one more
    for n in alive[width:]:
        n["status"], n["reason"] = "pruned", f"outside the best {width} diagnoses"
    return nodes, alive[:width]


def check_changes(changes: list[Change], kept: list[dict], registry: dict[str, Variable],
                  known_ids: set[str]) -> list[dict]:
    """Level 2: every proposed change is checked in code (AGT-070). A failing branch is pruned with its reason."""
    names = [d["name"] for d in kept]
    seen: dict[str, int] = {}
    leaves = []
    for c in changes:
        real = [i for i in c.evidence if i in known_ids]
        leaf = {"level": 2, "kind": "change", "diagnosis": c.diagnosis, "variable_id": c.variable_id,
                "new_value": c.new_value, "applies_when": c.applies_when, "revert_when": c.revert_when,
                "claim": c.claim, "evidence": real, "ids_dropped": len(c.evidence) - len(real), "score": c.score,
                "status": "kept", "reason": None}
        variable = registry.get(c.variable_id)
        seen[c.diagnosis] = seen.get(c.diagnosis, 0) + 1
        if c.diagnosis not in names:
            leaf["reason"] = "belongs to a diagnosis that did not survive level 1"
        elif c.diagnosis.startswith("random_variance"):
            leaf["reason"] = "random variance leads to Hold, never to a change"
        elif seen[c.diagnosis] > MAX_CHANGES:
            leaf["reason"] = f"more than {MAX_CHANGES} changes for one diagnosis"
        elif variable is None:
            leaf["reason"] = f"{c.variable_id} is not a variable an agent may propose"
        elif (problem := check_change(variable, c.new_value)) is not None:
            leaf["reason"] = problem
        elif c.new_value == variable.current:
            leaf["reason"] = "the proposed value is the current value"
        elif not real:
            leaf["reason"] = "cites no record that was retrieved"
        elif not c.applies_when.strip() or not c.revert_when.strip():
            leaf["reason"] = "does not say when it applies or when to revert it"
        else:
            leaf.update(current=variable.current, tier=variable.tier, low=variable.low, high=variable.high,
                        max_step=variable.max_step)
        if leaf["reason"]:
            leaf["status"] = "pruned"
        leaves.append(leaf)
    for d in kept:                                            # Hold is always a leaf (AGT-061)
        leaves.append({"level": 2, "kind": "hold", "diagnosis": d["name"], "claim": "make no change",
                       "evidence": [], "score": None, "status": "kept", "reason": None})
    for leaf in leaves:
        leaf["key"] = node_key(leaf)
    return leaves


def node_key(node: dict) -> str:
    """A node's name in the tree store: a diagnosis by its name, a leaf under its diagnosis."""
    if node["level"] == 1:
        return node["name"]
    return f"{node['diagnosis']}/" + ("hold" if node["kind"] == "hold" else f"{node['variable_id']}={node['new_value']:g}")


def store_tree(run: AgentRun, nodes: list[dict]) -> None:
    """Write the whole tree, pruned branches included, to the tree store (TOL-010). Changes proposed twice
    for the same diagnosis and value keep the first."""
    rows, seen = [], set()
    for n in nodes:
        key = n.get("key") or node_key(n)
        if key in seen:
            continue
        seen.add(key)
        rows.append({"key": key, "parent": None if n["level"] == 1 else n["diagnosis"], "level": n["level"],
                     "kind": "diagnosis" if n["level"] == 1 else n["kind"], "claim": n.get("claim"),
                     "variable_id": n.get("variable_id"), "new_value": n.get("new_value"), "evidence": n["evidence"],
                     "score": n.get("score"), "status": n["status"], "reason": n.get("reason")})
    run.need("metis", "tree_write", {"nodes": rows})


# ----------------------------------------------------------------------------- prompts
COMMON = """You are Metis, the Strategy Advisor in MintVyuha, a trading assistant for Indian equities.
A reviewer found a slice of trades performing below its expected band. You reason only from the RECORDS given.
Rules for every answer:
- Cite records by their ID in square brackets, e.g. FND-001. Never invent an ID. A claim with no record is not allowed,
  except for random_variance.
- A record from another market regime is weaker evidence: say so in the claim.
- Scores are between 0 and 1: how well the records support the claim.
- Keep every text under 60 words. Inside text never use double quotes or line breaks.
- Answer with ONE JSON object and nothing else.
"""

LEVEL1 = COMMON + """
TASK: list up to 4 possible diagnoses for the slice. You MUST include regime_shift and random_variance.
Other useful names: stop_too_tight, trailing_stop_too_tight, threshold_too_low, market_event, data_fault.
A value that differs from its default is worth a diagnosis of its own when the records about it fit the losses.
{"diagnoses": [{"name": "<snake_case>", "claim": "...", "evidence": ["<ID>", ...], "reasoning": "...", "score": 0.0}]}"""

LEVEL2 = COMMON + """
TASK: for each SURVIVING DIAGNOSIS propose up to 3 concrete changes, each to ONE variable from ALLOWED VARIABLES.
- new_value must lie between low and high and differ from current by no more than max_step.
- Say when the change applies (for example one regime only) and the condition for reverting it.
- Propose nothing for random_variance. An empty list is a valid answer when no change is justified.
{"changes": [{"diagnosis": "<name>", "variable_id": "<id>", "new_value": 0.0, "applies_when": "...",
              "revert_when": "...", "claim": "...", "evidence": ["<ID>", ...], "score": 0.0}]}"""


def run_metis(run: AgentRun, regime: dict, review: dict) -> dict:
    finding, card = review["finding"], review["flagged"]
    variables = run.need("metis", "variable_registry")["variables"]
    registry = {v["id"]: Variable(**v) for v in variables}
    records = retrieve(run, retrieval_plan(finding, regime["regime"], variables))
    known = set(records)
    run.log("metis", "rule", "retrieval", {"queries": 3 + len(variables)}, {"records": sorted(known)})
    moved = [f"{v['id']} is {v['current']:g} (default {v['default']:g})" for v in variables
             if isinstance(v["current"], (int, float)) and v["current"] != v["default"]]
    case = (f"FLAGGED SLICE: {json.dumps(card)}\nREVIEWER'S FINDING: {json.dumps(finding)}\n"
            f"VALUES THIS RUN TRADED WITH THAT DIFFER FROM THEIR DEFAULT: {'; '.join(moved) or 'none'}\n"
            f"MARKET REGIME: {regime['regime']} - {regime['summary']}\nRECORDS:\n{cite(records)}")

    level1 = run.ask("metis", "tree level 1: diagnoses", LEVEL1, [{"role": "user", "content": case}], Level1)
    nodes, kept = prune_diagnoses(level1.diagnoses, known)
    run.log("metis", "rule", "level 1 pruning", None, {"diagnoses": nodes})
    if not kept:
        store_tree(run, nodes)
        raise HoldWithTree("Metis: no diagnosis is supported by a retrieved record", {"records": sorted(known), "nodes": nodes})

    allowed = [{k: v[k] for k in ("id", "label", "unit", "tier", "current", "default", "low", "high", "max_step")}
               for v in variables]
    level2 = run.ask("metis", "tree level 2: changes", LEVEL2, [{"role": "user", "content":
                     f"{case}\nSURVIVING DIAGNOSES: {json.dumps([{k: d[k] for k in ('name', 'claim', 'score')} for d in kept])}\n"
                     f"ALLOWED VARIABLES: {json.dumps(allowed)}"}], Level2)
    leaves = check_changes(level2.changes, kept, registry, known)
    run.log("metis", "rule", "level 2 code checks", None, {"leaves": leaves})

    tree = {"records": sorted(known), "nodes": nodes + leaves}
    store_tree(run, nodes + leaves)
    context = {"case": case, "kept": kept, "allowed": allowed, "records": records}     # what a revision round starts from
    candidates = sorted([l for l in leaves if l["kind"] == "change" and l["status"] == "kept"], key=lambda l: -l["score"])
    if not candidates:
        raise HoldWithTree("Metis: no proposed change passed the code checks; Hold is the only leaf left", tree, context)
    return {"tree": tree, "candidates": candidates, "records": records, "context": context}


REVISE = COMMON + """
TASK: this is the revision round. Every change you proposed was refused; FEEDBACK FROM ROUND 1 gives each one with
the reason, and the critic's part scores and note where it was scored. Propose up to 2 revised changes for the
SURVIVING DIAGNOSES that answer that feedback: another allowed value, another variable from ALLOWED VARIABLES, or
records that support the change better.
- Do not send again a change the critic has already scored. new_value must lie between low and high and differ
  from current by no more than max_step. Say when the change applies and the condition for reverting it.
- An empty list is the right answer when the feedback shows that no change is justified.
{"changes": [{"diagnosis": "<name>", "variable_id": "<id>", "new_value": 0.0, "applies_when": "...",
              "revert_when": "...", "claim": "...", "evidence": ["<ID>", ...], "score": 0.0}]}"""


def revise(run: AgentRun, advice: dict, feedback: list[dict]) -> dict:
    """The revision round (AGT-076): Metis sees why each change of round 1 was refused and may put forward up to
    two revised changes. They pass the same code checks, and a change the critic has already scored is not
    accepted again. Returns advice of the same shape as round 1, holding only the revised changes."""
    context, tree = advice["context"], advice["tree"]
    records, kept = context["records"], context["kept"]
    registry = {v["id"]: Variable(**v) for v in run.need("metis", "variable_registry")["variables"]}
    level2 = run.ask("metis", "tree level 2: revised changes", REVISE, [{"role": "user", "content":
                     f"{context['case']}\nFEEDBACK FROM ROUND 1: {json.dumps(feedback)}\n"
                     f"SURVIVING DIAGNOSES: {json.dumps([{k: d[k] for k in ('name', 'claim', 'score')} for d in kept])}\n"
                     f"ALLOWED VARIABLES: {json.dumps(context['allowed'])}"}], Level2)
    leaves = [l for l in check_changes(level2.changes[:MAX_REVISED], kept, registry, set(records)) if l["kind"] == "change"]
    scored = {(f["variable_id"], f["new_value"]) for f in feedback if f.get("themis_score") is not None}
    for leaf in leaves:
        leaf["round"], leaf["key"] = 2, f"{leaf['key']}#round2"
        if leaf["status"] == "kept" and (leaf["variable_id"], leaf["new_value"]) in scored:
            leaf["status"], leaf["reason"] = "pruned", "the critic already scored this change in round 1"
    run.log("metis", "rule", "revision round: code checks", None, {"leaves": leaves})
    if leaves:
        store_tree(run, leaves)
    tree = {"records": tree["records"], "nodes": tree["nodes"] + leaves}
    candidates = sorted([l for l in leaves if l["status"] == "kept"], key=lambda l: -l["score"])
    if not candidates:
        raise HoldWithTree("Metis: no revised change passed the code checks" if leaves else
                           "Metis: proposed no revised change after the feedback", tree, context)
    return {"tree": tree, "candidates": candidates, "records": records, "context": context}


class HoldWithTree(Hold):
    """A Hold that still carries the whole tree, so pruned branches are stored too (AGT-066). With `context`
    the review can still go to the revision round."""
    def __init__(self, reason: str, tree: dict, context: dict | None = None):
        super().__init__(reason)
        self.tree, self.context = tree, context
