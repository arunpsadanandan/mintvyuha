"""Themis, the Risk Manager: scores every option independently; code turns the parts into one score
(FSD AGT-071 to AGT-075).

Themis has no research-memory tool and is not shown Metis's reasoning or scores. It sees each option with
the records that option cites, the registry facts and the risk status, and gives four part scores.
Code then applies the fixed weights, the cap for evidence from another regime, the cut at 0.5 and the order.
"""
from __future__ import annotations

import json

from pydantic import BaseModel, Field

from mintvyuha.agents.metis import Score
from mintvyuha.agents.run import AgentRun, Hold, Text
from mintvyuha.engine.compare import passes

WEIGHTS = {"evidence_support": 0.35, "regime_fit": 0.25, "contradiction": 0.20, "risk": 0.20}   # AGT-071
KEEP_AT = 0.5                 # options scoring lower are pruned (AGT-072)
OTHER_REGIME_CAP = 0.5        # an option backed only by another regime's evidence scores at most this (AGT-073)
HOLD = "HOLD"


class PartScores(BaseModel):
    option: str
    evidence_support: Score       # 1 = the cited records clearly support the option
    regime_fit: Score             # 1 = the evidence is from the current market regime
    contradiction: Score          # 1 = other records clearly contradict it
    risk: Score                   # 1 = a large or risky change; Hold carries no change risk
    note: Text = ""


class Verdict(BaseModel):
    scores: list[PartScores] = Field(default_factory=list)


def total(p: PartScores) -> float:
    """The weighted score: support and regime fit count for, contradiction and risk count against."""
    w = WEIGHTS
    return round(w["evidence_support"] * p.evidence_support + w["regime_fit"] * p.regime_fit
                 + w["contradiction"] * (1 - p.contradiction) + w["risk"] * (1 - p.risk), 3)


def only_other_regime(evidence: list[str], records: dict[str, dict], regime: str) -> bool:
    """True when not one cited record is from the current regime or regime-neutral."""
    regimes = [records[i]["regime"] for i in evidence if i in records]
    return bool(regimes) and not any(r in (regime, "any") for r in regimes)


def judge(options: list[dict], parts: dict[str, PartScores], records: dict[str, dict], regime: str) -> list[dict]:
    """Options with their final score, best first. Ties: Hold, then the smaller change, then more
    same-regime evidence (AGT-075)."""
    out = []
    for o in options:
        p = parts.get(o["option"])
        if p is None:
            out.append({**o, "themis_score": 0.0, "parts": None, "status": "pruned", "reason": "Themis gave no score"})
            continue
        score, reason = total(p), None
        if o["kind"] == "change" and only_other_regime(o["evidence"], records, regime) and score > OTHER_REGIME_CAP:
            score, reason = OTHER_REGIME_CAP, "capped: supported only by evidence from another regime"
        status = "kept"
        if o["kind"] == "change" and score < KEEP_AT:
            status, reason = "pruned", f"score {score} is below {KEEP_AT}"
        out.append({**o, "themis_score": score, "parts": p.model_dump(exclude={"option"}), "status": status, "reason": reason})

    def order(o):
        same = sum(1 for i in o.get("evidence", []) if records.get(i, {}).get("regime") == regime)
        size = abs(o["new_value"] - o["current"]) / (o["max_step"] or 1) if o["kind"] == "change" else 0.0
        return (-o["themis_score"], 0 if o["kind"] == "hold" else 1, size, -same)
    return sorted(out, key=order)


SYSTEM = """You are Themis, the Risk Manager in MintVyuha, a trading assistant for Indian equities.
You judge options independently. You did not write them and you owe them nothing. Doubt is your job.
For EVERY option, including HOLD, give four scores between 0 and 1:
  evidence_support  how well the option's own cited records support it (few trades or vague records = low)
  regime_fit        1 if that evidence is from the CURRENT regime, lower if from another regime or regime-neutral
  contradiction     how strongly any record shown contradicts the option (a past change that had no effect counts)
  risk              how large or risky the change is; HOLD has no change risk but can carry the risk of doing nothing
HOLD means make no change. Score it on the evidence that no change is the right call.
Keep each note under 40 words. Inside text never use double quotes or line breaks.
Answer with ONE JSON object and nothing else:
{"scores": [{"option": "<id>", "evidence_support": 0.0, "regime_fit": 0.0, "contradiction": 0.0, "risk": 0.0, "note": "..."}]}"""


def run_themis(run: AgentRun, regime: dict, review: dict, advice: dict, records: dict[str, dict]) -> list[dict]:
    """Score Metis's surviving changes and Hold. Returns every option with its score, best first."""
    risk = run.need("themis", "risk_quota_check")
    options = [{"option": f"C{i}", "kind": "change", **c} for i, c in enumerate(advice["candidates"], start=1)]
    options.append({"option": HOLD, "kind": "hold", "claim": "make no change", "evidence": []})
    shown = []
    for o in options:
        item = {"option": o["option"], "claim": o["claim"]}
        if o["kind"] == "change":
            item.update({k: o[k] for k in ("variable_id", "current", "new_value", "low", "high", "max_step", "tier",
                                           "applies_when", "revert_when")})
            item["cited_records"] = [{k: records[i][k] for k in ("id", "type", "regime", "date", "evidence_count", "text")}
                                     for i in o["evidence"] if i in records]
        shown.append(item)
    all_records = [{k: r[k] for k in ("id", "type", "variable_id", "regime", "text")} for r in records.values()]
    verdict = run.ask("themis", "score the options", SYSTEM, [{"role": "user", "content":
                      f"CURRENT REGIME: {regime['regime']}\nFLAGGED SLICE: {json.dumps(review['flagged'])}\n"
                      f"REVIEWER'S FINDING: {review['finding']['pattern']} - {review['finding']['summary']}\n"
                      f"RISK STATUS: {json.dumps(risk)}\nOPTIONS: {json.dumps(shown)}\n"
                      f"ALL RECORDS RETRIEVED FOR THIS CASE: {json.dumps(all_records)}"}], Verdict)
    parts = {p.option.strip().upper(): p for p in verdict.scores}
    judged = judge(options, parts, records, regime["regime"])
    run.log("themis", "rule", "weighted scores", {"weights": WEIGHTS, "keep_at": KEEP_AT},
            {"options": [{k: o.get(k) for k in ("option", "kind", "variable_id", "new_value", "themis_score", "status",
                                                 "reason", "parts")} for o in judged]})
    run.need("themis", "tree_write", {"nodes": [                 # the critic's scores go onto the same tree
        {"key": o.get("key", "hold"), "parent": o.get("diagnosis"), "level": 2, "kind": o["kind"], "claim": o["claim"],
         "variable_id": o.get("variable_id"), "new_value": o.get("new_value"), "evidence": o["evidence"],
         "themis_score": o["themis_score"], "status": o["status"], "reason": o["reason"]} for o in judged]})
    if parts.get(HOLD) is None:
        raise Hold("Themis did not score Hold, so no change can be compared with it")
    return judged


def test_change(run: AgentRun, picked: dict) -> dict:
    """Backtest the picked change against the run under review (AGT-074). Pass, or Hold with every reason.
    The backtest takes minutes and calls no model, so it runs off the run's clock."""
    with run.off_the_clock():
        result = run.need("themis", "backtest_change", {"variable_id": picked["variable_id"], "new_value": picked["new_value"]})
    owner = picked.get("owner", "framework")
    saved = run.tool("themis", "research_finding_write", {"result": result, "strategy": "all" if owner == "framework" else owner})
    passed, reasons = passes(result["comparison"])
    outcome = {**result, "passed": passed, "reasons": reasons,
               "memory_record": saved["data"]["record_id"] if saved["ok"] else None}
    run.log("themis", "rule", "backtest pass rule", {"change": result["change"]}, {"passed": passed, "reasons": reasons})
    if not passed:
        raise HoldWithBacktest(f"Themis: the backtest refused {picked['variable_id']} to {picked['new_value']:g}: "
                               + "; ".join(reasons), outcome)
    return outcome


class HoldWithBacktest(Hold):
    """A Hold that still carries the backtest, so the numbers are stored with the run."""
    def __init__(self, reason: str, backtest: dict):
        super().__init__(reason)
        self.backtest = backtest
