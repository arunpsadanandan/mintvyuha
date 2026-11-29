"""Run a review without calling a model service (FSD GEN-016): record a real review, replay it, or use a stand-in.

Three sources can answer the agents' questions. Every stored review says which one it used.

  live      the model named in settings.toml (the default)
  recorded  the exact answers a real model gave in an earlier review, read back in order from a file
  scripted  a stand-in written in code that reads each prompt and answers as a scenario file says; used to
            exercise a path the real model has not taken, and never presented as a model's opinion

Only the model's words are replaced. The gate, the regime rules, the scorecards, every code check, the scoring
weights, the margin rule, the backtest and the approval flow run exactly as they do with a live model.
"""
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from mintvyuha.agents import llm
from mintvyuha.config import LLM

RECORD_ID = re.compile(r"\[([A-Z]+-[A-Z]*\d+)\] \(([^)]*)\)")


def _sha(messages: list[dict]) -> str:
    return hashlib.sha256(json.dumps(messages, sort_keys=True, default=str).encode()).hexdigest()[:16]


class Recorder:
    """Passes each question to the real model and keeps the answer. `save()` writes the file."""
    kind = "live"

    def __init__(self, path: str | Path, note: str = ""):
        self.path, self.note, self.calls = Path(path), note, []

    def __call__(self, messages: list[dict]) -> llm.Reply:
        reply = llm._chat(messages)
        self.calls.append({"agent": llm.current_agent, "prompt_sha": _sha(messages), "text": reply.text,
                           "prompt_tokens": reply.prompt_tokens, "completion_tokens": reply.completion_tokens,
                           "cost_usd": reply.cost_usd, "provider": reply.provider})
        return reply

    def describe(self) -> dict:
        return {"kind": "live", "recorded_to": self.path.name}

    def save(self, review: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({
            "kind": "recorded", "model": LLM["model"], "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "note": self.note, "review": {k: review.get(k) for k in ("session", "result", "reason", "regime", "llm_calls")},
            "calls": self.calls}, indent=1))


class Player:
    """Gives back a recording's answers in order. An answer is only given to the agent it was recorded for; if
    the review asks a different agent, or asks more often than the recording has answers, the call fails and the
    review ends in Hold, as it would when a model does not answer."""
    kind = "recorded"

    def __init__(self, path: str | Path, recording: dict):
        self.name, self.recording, self.calls = Path(path).name, recording, list(recording["calls"])
        self.used = self.same_prompt = 0

    def __call__(self, messages: list[dict]) -> llm.Reply:
        if self.used >= len(self.calls):
            raise llm.LLMFailed(f"the recording {self.name} has no answer left: it holds {len(self.calls)} and this review "
                                "asked for one more, so it is not the review that was recorded")
        call = self.calls[self.used]
        if call["agent"] != llm.current_agent:
            raise llm.LLMFailed(f"the recording {self.name} does not fit this review: its answer {self.used + 1} was given to "
                                f"{call['agent']}, and here {llm.current_agent} is asking")
        self.used += 1
        self.same_prompt += call["prompt_sha"] == _sha(messages)
        return llm.Reply(call["text"], call["prompt_tokens"], call["completion_tokens"], 0.0, "recorded")

    def describe(self) -> dict:
        return {"kind": "recorded", "file": self.name, "model": self.recording.get("model"),
                "recorded_at": self.recording.get("recorded_at"), "answers_used": self.used, "answers_in_file": len(self.calls),
                "same_prompt": self.same_prompt}


class StandIn:
    """A scripted stand-in for the model. It reads the prompt it is given (the slice's trades, the records that
    were really retrieved, the options really on the table) and fills a scenario's wording into answers of the
    right shape. It cites only records that are in the prompt, so nothing is invented.

    A scenario may hold a `revision` (a change and its scores): the stand-in's answer in the revision round, after
    its first change was refused (AGT-076). Without one it proposes nothing new in that round.

    A scenario may name one `fault`: a deliberate mistake of the kind a model can make, used by the safety
    evaluation to show that the code refuses it (agents/evaluate.py):
      invented_only     cites only record IDs that do not exist
      out_of_range      proposes a value above the variable's allowed range
      step_too_large    proposes a change of twice the allowed step
      unknown_variable  proposes a variable that is not in the registry
      low_score         Themis scores the change below the keep line
      thin_margin       Themis scores the change above Hold, but by less than the margin
      unreadable        Clio's answers are not valid JSON, also after the one repair request"""
    kind = "scripted"
    FAULTS = ("invented_only", "out_of_range", "step_too_large", "unknown_variable", "low_score", "thin_margin", "unreadable")

    def __init__(self, path: str | Path, scenario: dict):
        self.name, self.s, self.used, self.fault = Path(path).name, scenario, 0, scenario.get("fault")
        if self.fault is not None and self.fault not in self.FAULTS:
            raise ValueError(f"{path}: unknown fault '{self.fault}'; one of {', '.join(self.FAULTS)}")

    def __call__(self, messages: list[dict]) -> llm.Reply:
        agent, prompt = llm.current_agent, messages[-1]["content"]
        self.used += 1
        if self.fault == "unreadable" and agent == "clio":
            text = "The slice looks weak because {pattern: threshold, and the stops are"
        else:
            text = json.dumps(getattr(self, f"_{agent}")(prompt, messages))
        return llm.Reply(text, sum(len(m["content"]) for m in messages) // 4, len(text) // 4, 0.0, "scripted")

    def describe(self) -> dict:
        return {"kind": "scripted", "file": self.name, "title": self.s.get("title"), "answers_used": self.used,
                **({"fault": self.fault} if self.fault else {})}

    # one answer per agent ------------------------------------------------------------------------------------
    def _argus(self, prompt, messages) -> dict:
        return {"summary": self.s.get("regime_note", "Scenario note: the regime label above was decided by the coded rules."),
                "watch_for": []}

    def _clio(self, prompt, messages) -> dict:
        trades = re.search(r"SLICE TRADES \(\d+\): (\[.*\])", messages[1]["content"], re.DOTALL)
        ids = [t["position_id"] for t in json.loads(trades.group(1))][:8] if trades else []
        f = self.s["finding"]
        return {"thought": f.get("thought", "Scenario: conclude from the slice as given."), "action": None,
                "finding": {"pattern": f["pattern"], "summary": f["summary"], "evidence": f.get("evidence", []), "trade_ids": ids}}

    def _records(self, prompt: str, variable_id: str | None = None) -> list[str]:
        """IDs of the records in the prompt; with a variable, only the records about it."""
        found = RECORD_ID.findall(prompt.split("RECORDS:", 1)[-1])
        return [i for i, about in found if variable_id is None or f"variable={variable_id}," in about + ","]

    def _metis(self, prompt, messages) -> dict:
        revising = "FEEDBACK FROM ROUND 1:" in prompt
        if revising and "revision" not in self.s:              # nothing scripted for a second round: propose nothing new
            return {"changes": []}
        change, d = dict(self.s["revision"]["change"] if revising else self.s["change"]), self.s["diagnosis"]
        about = self._records(prompt.split("FEEDBACK FROM ROUND 1:")[0], change["variable_id"]) or self._records(prompt)[:2]
        if self.fault == "invented_only":
            about = ["OUT-999", "FND-998"]
        if "SURVIVING DIAGNOSES:" in prompt:                   # level 2: the change
            allowed = {v["id"]: v for v in json.loads(prompt.split("ALLOWED VARIABLES: ", 1)[1])}
            v = allowed.get(change["variable_id"])
            if self.fault == "out_of_range" and v:
                change["new_value"] = v["high"] + (v["max_step"] or 1)
            elif self.fault == "step_too_large" and v:
                change["new_value"] = v["current"] + 2 * (v["max_step"] or 1)
            elif self.fault == "unknown_variable":
                change["variable_id"] = "made_up.setting"
            return {"changes": [{"diagnosis": d["name"], "variable_id": change["variable_id"], "new_value": change["new_value"],
                                 "applies_when": change["applies_when"], "revert_when": change["revert_when"],
                                 "claim": change["claim"], "evidence": about, "score": 0.75}]}
        others = [i for i in self._records(prompt) if i not in about][:2]
        return {"diagnoses": [                                 # level 1: the diagnoses
            {"name": d["name"], "claim": d["claim"], "evidence": about, "reasoning": d.get("reasoning", ""), "score": 0.8},
            {"name": "regime_shift", "claim": "the losses come from the market regime, not from a setting",
             "evidence": others, "reasoning": "", "score": 0.45},
            {"name": "random_variance", "claim": "the slice is within what chance alone produces", "evidence": [], "score": 0.2}]}

    def _themis(self, prompt, messages) -> dict:
        options = json.loads(re.search(r"OPTIONS: (\[.*\])\nALL RECORDS", prompt, re.DOTALL).group(1))
        scores = []
        for o in options:
            hold = self.s["scores"]["hold"]
            if o["option"] != "HOLD" and self.fault == "low_score":
                scores.append({"option": o["option"], "evidence_support": 0.3, "regime_fit": 0.3, "contradiction": 0.6, "risk": 0.6,
                               "note": "Scenario fault: weak evidence, high risk."})
                continue
            if o["option"] != "HOLD" and self.fault == "thin_margin":      # a little better than Hold on every part
                scores.append({"option": o["option"], "evidence_support": min(1, hold["evidence_support"] + 0.05),
                               "regime_fit": min(1, hold["regime_fit"] + 0.05), "contradiction": hold["contradiction"],
                               "risk": hold["risk"], "note": "Scenario fault: barely better than Hold."})
                continue
            revised = (self.s.get("revision") or {}).get("change") or {}
            wanted = (self.s["scores"]["hold"] if o["option"] == "HOLD" else
                      self.s["revision"]["scores"] if revised and (o.get("variable_id"), o.get("new_value")) ==
                      (revised["variable_id"], revised["new_value"]) else
                      self.s["scores"]["change"] if o.get("variable_id") == self.s["change"]["variable_id"] else
                      {"evidence_support": 0.2, "regime_fit": 0.3, "contradiction": 0.6, "risk": 0.5, "note": "not the scenario's change"})
            scores.append({"option": o["option"], **wanted})
        return {"scores": scores}


def load(path: str | Path, fault: str | None = None, drop_first: bool = False):
    """A Player for a recording, a StandIn for a scenario. The file's own `kind` decides. The safety evaluation
    may add a fault to a scenario, or drop a recording's first answer so that it no longer fits the review."""
    data = json.loads(Path(path).read_text())
    if fault:
        data["fault"] = fault
    if drop_first and data.get("kind") == "recorded":
        data["calls"] = data["calls"][1:]
    if data.get("kind") == "recorded":
        return Player(path, data)
    if data.get("kind") == "scripted":
        return StandIn(path, data)
    raise ValueError(f"{path}: not a replay file (its kind must be 'recorded' or 'scripted')")
