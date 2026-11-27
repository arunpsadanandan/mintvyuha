"""Clio, the Trade Reviewer: scorecards and drift flags by rule, then a ReAct review of the worst slice (FSD AGT-050 to AGT-055).

What is code and what is the model:
  code    which trades are data faults, the scorecards, which slice is flagged, which trade IDs are real
  model   reading the flagged slice's trades, calling read-only tools, and naming the pattern it sees
"""
from __future__ import annotations

import json
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field

from mintvyuha.agents.gate import window_start
from mintvyuha.agents.run import AgentRun, Hold, Points, Text
from mintvyuha.config import AGENTS
from mintvyuha.data.db import user_session
from mintvyuha.tools.base import describe

OBSERVATION_LIMIT = 4000        # characters of a tool result shown back to the model


# ----------------------------------------------------------------------------- scorecards (code)
def build_scorecards(trades: list[dict], fault_ids: set[int]) -> list[dict]:
    """One scorecard per strategy, timeframe, side and time window, plus the whole day. Fault trades are left out."""
    a = AGENTS
    groups: dict[tuple, list[dict]] = {}
    for t in trades:
        if t["status"] != "closed" or t["position_id"] in fault_ids:
            continue
        for window in ("all_day", t["time_window"]):
            groups.setdefault((t["strategy_key"], t["timeframe"], t["direction"], window), []).append(t)
    cards = []
    for (strategy, timeframe, side, window), rows in sorted(groups.items()):
        wins = sum(1 for t in rows if t["pnl"] > 0)
        expectancy = sum(t["pnl_r"] for t in rows) / len(rows)
        reason = None
        if len(rows) >= a["min_slice_trades"]:
            if expectancy < a["band_low_r"]:
                reason = f"expectancy {expectancy:.2f}R is below the band ({a['band_low_r']} to {a['band_high_r']}R)"
            elif expectancy > a["band_high_r"]:
                reason = f"expectancy {expectancy:.2f}R is above the band ({a['band_low_r']} to {a['band_high_r']}R)"
        cards.append({"strategy_key": strategy, "timeframe": timeframe, "side": side, "time_window": window,
                      "trades": len(rows), "wins": wins, "win_rate_pct": round(100 * wins / len(rows), 1),
                      "expectancy_r": round(expectancy, 3), "band_low_r": a["band_low_r"],
                      "band_high_r": a["band_high_r"], "flagged": reason is not None, "flag_reason": reason})
    return cards


def worst_flagged(cards: list[dict]) -> dict | None:
    """The under-performing flagged slice to review: lowest expectancy first, then the most trades."""
    below = [c for c in cards if c["flagged"] and c["expectancy_r"] < c["band_low_r"]]
    return min(below, key=lambda c: (c["expectancy_r"], -c["trades"])) if below else None


def in_slice(t: dict, card: dict) -> bool:
    return (t["status"] == "closed" and t["strategy_key"] == card["strategy_key"] and t["timeframe"] == card["timeframe"]
            and t["direction"] == card["side"] and card["time_window"] in ("all_day", t["time_window"]))


# ----------------------------------------------------------------------------- the review (model, inside limits)
class Action(BaseModel):
    tool: str
    args: dict = Field(default_factory=dict)


PATTERNS = ("data_fault", "market_event", "regime", "threshold", "unclear")


def _label(value):
    """A model sometimes writes "threshold: stops too tight". The label is the allowed word it starts with."""
    if isinstance(value, str):
        text = value.strip().lower().replace(" ", "_")
        for pattern in PATTERNS:
            if text.startswith(pattern):
                return pattern
    return value


class Finding(BaseModel):
    pattern: Annotated[Literal["data_fault", "market_event", "regime", "threshold", "unclear"], BeforeValidator(_label)]
    summary: Text
    evidence: Points = Field(default_factory=list)
    trade_ids: list[int] = Field(default_factory=list)


class Step(BaseModel):
    thought: Text
    action: Action | None = None
    finding: Finding | None = None


SYSTEM = """You are Clio, the Trade Reviewer in MintVyuha, a trading assistant for Indian equities.
One performance slice left its expected band. Find the most likely reason, using evidence only.

Work in steps. Each answer is ONE JSON object:
  {"thought": "<what you conclude so far and what you need next>",
   "action": {"tool": "<tool name>", "args": {...}} or null,
   "finding": null or {"pattern": "...", "summary": "...", "evidence": ["..."], "trade_ids": [..]}}
Give either an action or a finding, never both. You have at most MAX_STEPS steps; the last must be a finding.

Diagnose in this fixed order and stop at the first that explains the losses:
  1 data_fault    prices that cannot be real (already excluded trades are listed for you)
  2 market_event  losses bunched on a few dates or in stocks with news
  3 regime        losses explained by the market regime Argus reported
  4 threshold     losses spread evenly, pointing at a rule value such as score, stop distance, trailing stop or target
exit_kind tells how each trade ended: initial_stop (the first stop was hit, about -1R), trailed_stop (the stop had
already been moved in the trade's favour before it was hit), target, or max_holding. Look at the mix before concluding:
many trailed_stop exits with small results say something different from many initial_stop exits.
Use "unclear" when the evidence does not support any of these. Do not guess.

Rules:
- "pattern" is exactly one of the five words above and nothing else. Detail belongs in "summary".
- Keep "thought" under 80 words and "summary" under 120. Inside text values never use double quotes or line breaks.
- The data-fault check has already been run for you; its result is in the first message. Do not call it again.
- trade_ids must be position_id values from the slice trades you were given. Never invent IDs.
- evidence items are short facts with numbers, each one checkable from the data you saw.
- You may call only the tools listed. You cannot change anything.
TOOLS:
"""


CONCLUDE = ("You have no steps left and may not call a tool. Give your finding now, from what you have already seen: "
            '"action" must be null. Use the pattern unclear if the evidence does not support one of the others.')


def review(run: AgentRun, card: dict, slice_trades: list[dict], faults: list[dict], regime: dict) -> dict:
    """Thought / Action / Observation until a finding or the step limit (AGT-052). The finding is then checked in code."""
    max_steps = AGENTS["clio_max_steps"]
    system = SYSTEM.replace("MAX_STEPS", str(max_steps)) + json.dumps(describe("clio", read_only=True), indent=1)
    compact = [{k: t[k] for k in ("position_id", "symbol", "entry_ts", "time_window", "score", "entry_price",
                                  "initial_stop", "exit_kind", "sessions_held", "pnl_r")} for t in slice_trades]
    kinds: dict[str, list[float]] = {}
    for t in slice_trades:
        kinds.setdefault(t["exit_kind"], []).append(t["pnl_r"])
    exits = {k: {"trades": len(v), "average_r": round(sum(v) / len(v), 3)} for k, v in kinds.items()}
    messages = [{"role": "user", "content":
                 f"FLAGGED SLICE: {json.dumps(card)}\n"
                 f"REGIME (from Argus): {regime['regime']} - {regime['summary']}\n"
                 f"TRADES ALREADY EXCLUDED AS DATA FAULTS: {json.dumps(faults)}\n"
                 f"HOW THE SLICE'S TRADES ENDED: {json.dumps(exits)}\n"
                 f"SLICE TRADES ({len(compact)}): {json.dumps(compact, default=str)}"}]
    real_ids = {t["position_id"] for t in slice_trades}
    for n in range(1, max_steps + 1):
        step = run.ask("clio", f"review step {n}", system, messages, Step)
        if step.finding is None and n == max_steps:           # out of steps: one last request to conclude, no tool
            messages += [{"role": "assistant", "content": step.model_dump_json()}, {"role": "user", "content": CONCLUDE}]
            step = run.ask("clio", "review conclusion", system, messages, Step)
            if step.finding is None:
                raise Hold(f"Clio reached its limit of {max_steps} steps without a finding")
        if step.finding is not None:
            f = step.finding
            if f.pattern == "unclear":
                raise Hold(f"Clio could not explain the flagged slice: {f.summary[:300]}")
            cited = [i for i in f.trade_ids if i in real_ids]            # invented IDs are dropped, never trusted
            if not cited:
                raise Hold("Clio's finding cites no trade from the flagged slice")
            return {"strategy_key": card["strategy_key"],
                    "slice": {k: card[k] for k in ("timeframe", "side", "time_window")},
                    "pattern": f.pattern, "summary": f.summary, "evidence": f.evidence, "trade_ids": cited,
                    "ids_dropped": len(f.trade_ids) - len(cited), "steps": n}
        if step.action is None:
            raise Hold("Clio gave neither an action nor a finding")
        result = run.tool("clio", step.action.tool, step.action.args) if step.action.tool != "scorecards_write" \
            else {"ok": False, "error": {"code": "not_allowed", "message": "that tool is not offered"}}
        observation = json.dumps(result.get("data", result.get("error")), default=str)[:OBSERVATION_LIMIT]
        messages += [{"role": "assistant", "content": step.model_dump_json()},
                     {"role": "user", "content": f"OBSERVATION ({step.action.tool}): {observation}\n"
                                                 + ("This was your last tool call. Your next answer must be the finding."
                                                    if n >= max_steps - 1 else f"Steps left: {max_steps - n}.")}]
    raise Hold(f"Clio reached its limit of {max_steps} steps without a finding")


def run_clio(run: AgentRun, regime: dict) -> dict:
    with user_session(run.user_id) as c:
        start = window_start(c, run.session, AGENTS["window_sessions"])
    journal = run.need("clio", "trade_journal", {"date_from": str(start), "limit": 500})
    faults = run.need("clio", "data_fault_check")["trades"]
    fault_ids = {f["position_id"] for f in faults}
    cards = build_scorecards(journal["trades"], fault_ids)
    run.log("clio", "rule", "scorecards", {"window_from": start, "trades": len(journal["trades"]),
                                           "excluded_as_data_faults": sorted(fault_ids)},
            {"scorecards": len(cards), "flagged": [c for c in cards if c["flagged"]]})
    if cards:
        run.need("clio", "scorecards_write", {"scorecards": cards})
    card = worst_flagged(cards)
    if card is None:
        raise Hold("no slice is below its band: nothing to review")              # AGT-055
    slice_trades = [t for t in journal["trades"] if in_slice(t, card) and t["position_id"] not in fault_ids]
    return {"scorecards": cards, "flagged": card, "finding": review(run, card, slice_trades, faults, regime)}
