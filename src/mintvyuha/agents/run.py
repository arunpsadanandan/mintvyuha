"""One agent run: its limits, its trace, and the only doors to tools and the model (FSD AGT-005 to AGT-012).

Agents never call a tool or the model directly. They ask the run, which enforces the limits, records
every step in the database and in a trace file, and ends the run in Hold when something cannot be trusted.
"""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from typing import Annotated, Any, TypeVar

import pandas as pd
from psycopg.types.json import Jsonb
from pydantic import BaseModel, BeforeValidator, ValidationError

from mintvyuha.agents import llm
from mintvyuha.config import AGENTS, PATHS
from mintvyuha.data.db import user_session
import mintvyuha.tools.readers  # noqa: F401  (registers the tools)
from mintvyuha.tools import base as tools
from mintvyuha.tools import mcp_client
from mintvyuha.tools.base import ToolContext, to_plain

T = TypeVar("T", bound=BaseModel)


def _cut(limit: int):
    return BeforeValidator(lambda v: v[:limit] if isinstance(v, (str, list)) else v)


# Free text and lists from a model are shortened to fit, never refused: a long answer is not a wrong answer.
Text = Annotated[str, _cut(1200)]
Points = Annotated[list[str], _cut(8)]
CLOSE = pd.Timedelta(hours=15, minutes=30)


REPAIR = ("Your answer could not be read: {problem}. Send the SAME answer again as one valid JSON object and nothing "
          "else. Inside text values use no double quotes and no line breaks.")


class Hold(Exception):
    """End the run with no change. Hold is the default result; the reason is always recorded (AGT-005)."""
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class AgentRun:
    def __init__(self, user_id: int, horizon: str, session, source_run_id: int | None):
        self.user_id, self.horizon, self.source_run_id = user_id, horizon, source_run_id
        self.session = pd.Timestamp(session).date()
        self.as_of = pd.Timestamp(self.session).tz_localize("Asia/Kolkata") + CLOSE     # the run's clock: that close
        self.seq = self.llm_calls = 0
        self.cost = 0.0
        self.started = time.monotonic()
        self.off_clock = 0.0                # seconds spent in long deterministic work, not counted against the limit
        with user_session(user_id) as c:
            self.id = c.execute(
                "INSERT INTO usr.agent_runs (user_id, horizon, session, source_run_id) VALUES (%s,%s,%s,%s) "
                "RETURNING agent_run_id", (user_id, horizon, self.session, source_run_id)).fetchone()[0]
        PATHS["traces_dir"].mkdir(parents=True, exist_ok=True)
        self.trace_file = PATHS["traces_dir"] / f"agent_run_{self.id}.jsonl"

    # ------------------------------------------------------------------ the trace
    def log(self, agent: str, kind: str, name: str, input: Any = None, output: Any = None, ms: int = 0) -> None:
        """Record one step. Each step is saved at once, so the trace survives a failure later in the run."""
        self.seq += 1
        step = {"seq": self.seq, "agent": agent, "kind": kind, "name": name, "input": to_plain(input),
                "output": to_plain(output), "ms": ms}
        with user_session(self.user_id) as c:
            c.execute(
                "INSERT INTO usr.agent_steps (user_id, agent_run_id, seq, agent, kind, name, input, output, ms) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (self.user_id, self.id, self.seq, agent, kind, name, Jsonb(step["input"]), Jsonb(step["output"]), ms))
        with open(self.trace_file, "a", encoding="utf-8") as f:
            f.write(json.dumps({"agent_run_id": self.id, **step}) + "\n")

    # ------------------------------------------------------------------ tools
    def tool(self, agent: str, name: str, args: dict | None = None) -> dict:
        """Call a tool as `agent`. A failed call is retried once (AGT-012). Returns the tool's structured result."""
        ctx = ToolContext(user_id=self.user_id, agent=agent, as_of=self.as_of, horizon=self.horizon,
                          run_id=self.id, source_run_id=self.source_run_id)
        started = time.monotonic()
        send = mcp_client.call if AGENTS["tool_transport"] == "mcp" else tools.call     # TOL-001: over MCP unless set to "direct"
        result = send(ctx, name, args)
        if not result["ok"] and result["error"]["code"] == "failed":
            result = send(ctx, name, args)
        self.log(agent, "tool", name, args or {}, result, int((time.monotonic() - started) * 1000))
        return result

    @contextmanager
    def off_the_clock(self):
        """Work inside this block (a backtest takes minutes) does not count against the run's time limit,
        which exists to cap time spent with the model."""
        started = time.monotonic()
        try:
            yield
        finally:
            self.off_clock += time.monotonic() - started

    def need(self, agent: str, name: str, args: dict | None = None) -> dict:
        """A tool result the run cannot go on without: its data, or Hold. Never a guess."""
        result = self.tool(agent, name, args)
        if not result["ok"]:
            raise Hold(f"{name} failed: {result['error']['message']}")
        return result["data"]

    # ------------------------------------------------------------------ the model
    def ask(self, agent: str, name: str, system: str, messages: list[dict], schema: type[T]) -> T:
        """One question to the model whose answer must match `schema`.

        An answer that cannot be read gets one repair request: the model is shown the error and asked to send
        the same answer as valid JSON. A second unreadable answer ends the run in Hold (AGT-006). Limits,
        spending caps and a model that does not answer end in Hold as well.
        """
        full = [{"role": "system", "content": system}, *messages]
        for attempt in ("answer", "repair"):
            reply, ms = self._call(agent, name, full)
            try:
                parsed = schema(**llm.json_from(reply.text))
            except (ValueError, ValidationError, TypeError) as exc:
                problem = " ".join(str(exc).split())[:200]
                self.log(agent, "llm", name, {"messages": full}, {"text": reply.text, "error": problem}, ms)
                if attempt == "repair":
                    raise Hold(f"{agent}'s answer could not be read as {schema.__name__}: {problem}") from None
                full = full + [{"role": "assistant", "content": reply.text},
                               {"role": "user", "content": REPAIR.format(problem=problem)}]
                name = f"{name} (repair)"
                continue
            self.log(agent, "llm", name, {"messages": full},
                     {"text": reply.text, "tokens": [reply.prompt_tokens, reply.completion_tokens],
                      "cost_usd": reply.cost_usd, "provider": reply.provider}, ms)
            return parsed

    def _call(self, agent: str, name: str, full: list[dict]) -> tuple[llm.Reply, int]:
        """One counted model call, inside the run's limits and the spending caps."""
        if self.llm_calls >= AGENTS["max_llm_calls"]:
            raise Hold(f"the limit of {AGENTS['max_llm_calls']} LLM calls per run was reached")
        if time.monotonic() - self.started - self.off_clock > AGENTS["max_seconds"]:
            raise Hold(f"the limit of {AGENTS['max_seconds']} seconds per run was reached")
        self.llm_calls += 1
        started = time.monotonic()
        reply, failure = None, None
        try:
            with user_session(self.user_id) as c:
                try:
                    reply = llm.ask(c, self.user_id, agent, full, self.id)
                except llm.LLMFailed as exc:               # caught inside, so the record of the failed call is kept
                    failure = exc
        except llm.BudgetReached as exc:
            self.log(agent, "llm", name, {"messages": full}, {"error": str(exc)})
            raise Hold(str(exc)) from None
        if failure is not None:
            self.log(agent, "llm", name, {"messages": full}, {"error": str(failure)})
            raise Hold(f"the model did not answer: {failure}") from None
        self.cost += reply.cost_usd
        return reply, int((time.monotonic() - started) * 1000)

    # ------------------------------------------------------------------ the end
    def finish(self, result: str, reason: str | None = None, regime: str | None = None,
               state: dict | None = None, failed: bool = False) -> dict:
        state = {**(state or {}), "model_source": llm.source()}      # live model, recording or stand-in: always stored
        self.log("athena", "decision", result, {"reason": reason}, state)
        with user_session(self.user_id) as c:
            c.execute(
                "UPDATE usr.agent_runs SET status = %s, result = %s, reason = %s, regime = %s, llm_calls = %s, "
                "cost_usd = %s, finished_at = now(), state = %s WHERE agent_run_id = %s",
                ("failed" if failed else "done", result, reason, regime, self.llm_calls, self.cost,
                 Jsonb(to_plain(state)), self.id))
        return {"agent_run_id": self.id, "session": str(self.session), "result": result, "reason": reason,
                "regime": regime, "llm_calls": self.llm_calls, "cost_usd": round(self.cost, 6),
                "steps": self.seq, "trace_file": str(self.trace_file)}
