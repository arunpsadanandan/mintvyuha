"""The tool rules that hold for every call (FSD TOL-011, TOL-013 to TOL-015, AGT-010). No database needed."""
import re

import pandas as pd
import pytest
from pydantic import BaseModel

import mintvyuha.tools.readers  # noqa: F401  (registers the tools)
from mintvyuha.tools import base
from mintvyuha.tools.base import TOOLS, ToolContext, ToolError, call, describe, to_plain

NOW = pd.Timestamp("2026-10-30 15:30", tz="Asia/Kolkata")


def ctx(agent="metis"):
    return ToolContext(user_id=1, agent=agent, as_of=NOW)


class EchoArgs(BaseModel):
    n: int = 1


@pytest.fixture
def echo():
    """A throw-away tool that needs no database."""
    def fn(ctx, c, a):
        if a.n < 0:
            raise ToolError("no_data", "nothing for a negative n")
        if a.n == 0:
            raise RuntimeError("the backend fell over")
        return {"n": a.n, "user": ctx.user_id, "at": ctx.as_of}
    base.tool("echo", "test tool", EchoArgs, agents=("metis",), needs_db=False)(fn)
    yield
    del TOOLS["echo"]


def test_each_agent_is_offered_only_its_own_tools():
    offered = {agent: {t["name"] for t in describe(agent)} for agent in base.AGENTS}
    assert offered["argus"] == {"market_data", "indicators", "market_index"}
    assert offered["clio"] == {"market_data", "indicators", "trade_journal", "data_fault_check", "scorecards_write",
                               "scorecards_read"}
    assert "scorecards_write" not in {t["name"] for t in describe("clio", read_only=True)}   # never a model's free choice
    assert offered["metis"] == {"research_memory_search", "variable_registry", "tree_write", "tree_read"}
    assert offered["themis"] == {"variable_registry", "risk_quota_check", "backtest_change", "research_finding_write",
                                 "tree_write", "tree_read"}
    assert offered["athena"] == {"variable_registry", "proposal_write", "tree_read"}
    assert "research_memory_search" not in offered["themis"]      # the critic never sees the advisor's lessons
    assert all("parameters" in t for t in describe("clio"))


def test_no_tool_can_place_cancel_or_size_an_order():
    assert not [name for name in TOOLS if re.search(r"order|place|cancel|size|buy|sell", name)]


def test_a_call_outside_the_agents_role_is_refused_by_code(echo):
    assert call(ctx("argus"), "echo")["error"]["code"] == "not_allowed"
    assert call(ctx("argus"), "trade_journal")["error"]["code"] == "not_allowed"
    assert call(ctx(), "no_such_tool")["error"]["code"] == "unknown_tool"


def test_arguments_are_checked_before_the_tool_runs(echo):
    assert call(ctx(), "echo", {"n": "many"})["error"]["code"] == "bad_arguments"
    assert call(ctx(), "echo", {"user_id": 2})["data"]["user"] == 1     # the acting user cannot be overridden


def test_results_and_failures_are_structured(echo):
    assert call(ctx(), "echo", {"n": 3}) == {"ok": True, "tool": "echo",
                                             "data": {"n": 3, "user": 1, "at": "2026-10-30T15:30:00+05:30"}}
    assert call(ctx(), "echo", {"n": -1})["error"] == {"code": "no_data", "message": "nothing for a negative n"}
    failed = call(ctx(), "echo", {"n": 0})
    assert failed["ok"] is False and failed["error"]["code"] == "failed" and "fell over" in failed["error"]["message"]


def test_to_plain_makes_json_safe_values():
    import numpy as np
    from decimal import Decimal
    assert to_plain({"a": np.float64(1.5), "b": np.int64(2), "c": float("nan"), "d": Decimal("3.25"),
                     "e": [pd.Timestamp("2026-10-30").date()], "f": True}) == \
        {"a": 1.5, "b": 2, "c": None, "d": 3.25, "e": ["2026-10-30"], "f": True}
