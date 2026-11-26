"""How a tool is declared, who may call it, and the one function that runs it (FSD TOL-011 to TOL-015).

Rules enforced here, in code, for every call:
  - the acting user comes from the context, never from the model's arguments, and the tool runs inside
    that user's database session, so it can only see that user's rows (TOL-011)
  - an agent can call only the tools its role is allowed (TOL-013, table in FSD 10.2)
  - arguments are checked against a schema before the tool runs
  - the result is always {"ok": true, "data": ...} or {"ok": false, "error": {"code", "message"}} (TOL-015)
"""
from __future__ import annotations

import datetime as dt
import math
from collections.abc import Callable
from dataclasses import asdict, dataclass, is_dataclass
from typing import Any

import pandas as pd
from pydantic import BaseModel, ValidationError

from mintvyuha.data.db import user_session

AGENTS = ("argus", "clio", "metis", "themis", "athena")


@dataclass(frozen=True)
class ToolContext:
    """Who is calling, for which run, and what time it is for that run. Set by code before any agent starts."""
    user_id: int
    agent: str
    as_of: pd.Timestamp                 # the run's clock: tools show nothing later than this (TOL-012)
    horizon: str = "swing"
    run_id: int | None = None           # the agent run, for the call log
    source_run_id: int | None = None    # the trading run under review (usr.runs); None = live paper trading


class ToolError(Exception):
    """A tool's own, expected failure, e.g. no data for that symbol."""
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params: type[BaseModel]             # the arguments an agent may pass
    fn: Callable[..., Any]              # fn(ctx, c, args) -> data
    agents: frozenset[str]              # roles allowed to call it
    needs_db: bool = True
    writes: bool = False                # a tool that stores something; never offered to a model's free choice


TOOLS: dict[str, Tool] = {}


def tool(name: str, description: str, params: type[BaseModel], agents: tuple[str, ...], needs_db: bool = True,
         writes: bool = False):
    """Register a function as a tool."""
    unknown = set(agents) - set(AGENTS)
    if unknown:
        raise ValueError(f"tool {name}: unknown agent(s) {sorted(unknown)}")

    def register(fn):
        TOOLS[name] = Tool(name, description, params, fn, frozenset(agents), needs_db, writes)
        return fn
    return register


def to_plain(value: Any) -> Any:
    """Anything a tool returns -> plain JSON values (times become text, NaN becomes null)."""
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, dict):
        return {str(k): to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_plain(v) for v in value]
    if isinstance(value, (pd.Timestamp, dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, bool) or value is None or isinstance(value, (str, int)):
        return value
    if hasattr(value, "__float__"):                       # float, Decimal and numpy numbers
        number = float(value)
        return None if math.isnan(number) else (int(number) if hasattr(value, "__index__") else number)
    return str(value)


def _fail(name: str, code: str, message: str) -> dict:
    return {"ok": False, "tool": name, "error": {"code": code, "message": message}}


def call(ctx: ToolContext, name: str, args: dict | None = None) -> dict:
    """Run one tool for one agent. Never raises: a refusal or failure comes back as a structured error."""
    t = TOOLS.get(name)
    if t is None:
        return _fail(name, "unknown_tool", f"there is no tool named {name!r}")
    if ctx.agent not in t.agents:
        return _fail(name, "not_allowed", f"{ctx.agent} may not call {name}")
    try:
        parsed = t.params(**(args or {}))
    except (ValidationError, TypeError) as exc:
        return _fail(name, "bad_arguments", str(exc))
    try:
        if t.needs_db:
            with user_session(ctx.user_id) as c:
                data = t.fn(ctx, c, parsed)
        else:
            data = t.fn(ctx, None, parsed)
    except ToolError as exc:
        return _fail(name, exc.code, str(exc))
    except Exception as exc:                              # database down, index missing, ...: reported, not guessed
        return _fail(name, "failed", f"{type(exc).__name__}: {exc}")
    return {"ok": True, "tool": name, "data": to_plain(data)}


def describe(agent: str, read_only: bool = False) -> list[dict]:
    """The tools one agent is offered, with the argument schema a model needs to call them."""
    return [{"name": t.name, "description": t.description, "parameters": t.params.model_json_schema()}
            for t in TOOLS.values() if agent in t.agents and not (read_only and t.writes)]
