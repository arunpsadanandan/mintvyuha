"""The one place that talks to the LLM (FSD LLM-001 to LLM-010): spending caps, the call itself, and its record.

The service, the model and the key are settings, not code: any service with an OpenAI-compatible endpoint
works (OpenRouter by default). Before each call the caps are checked; after each call the tokens, cost
and time are stored in the user's space.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlparse

from mintvyuha.config import LLM, LLM_API_KEY, LLM_BUDGET


class BudgetReached(Exception):
    """A spending cap is used up. The agent run ends in Hold; trading is not affected (LLM-006)."""


class LLMFailed(Exception):
    """The model did not answer. No fallback model is tried (LLM-009)."""


@dataclass
class Reply:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    provider: str | None = None


def uses_openrouter() -> bool:
    return "openrouter.ai" in LLM["base_url"]


def request_extras() -> dict:
    """Fields only OpenRouter understands (its provider routing). Any other service gets a plain request."""
    return {"provider": LLM.get("provider", {})} if uses_openrouter() else {}


def call_cost(reported, prompt_tokens: int, completion_tokens: int) -> float:
    """What one call cost, in US dollars.

    The service's own figure when it gives one (OpenRouter does); otherwise tokens x price when prices are
    set in settings.toml; otherwise 0. In that last case the daily token cap is what limits spending.
    """
    if reported is not None:
        return float(reported)
    return (prompt_tokens * LLM.get("price_in_per_million", 0.0)
            + completion_tokens * LLM.get("price_out_per_million", 0.0)) / 1_000_000


def check_setup() -> None:
    if not LLM_API_KEY:
        raise LLMFailed("no API key: set LLM_API_KEY in .env")


def _chat(messages: list[dict]) -> Reply:
    """One call to whichever OpenAI-compatible service settings.toml names."""
    check_setup()
    from openai import OpenAI
    client = OpenAI(base_url=LLM["base_url"], api_key=LLM_API_KEY, timeout=LLM["timeout_seconds"],
                    max_retries=1)     # one retry on a dropped connection, then Hold (the rule tools follow, AGT-012)
    try:
        r = client.chat.completions.create(
            model=LLM["model"], temperature=LLM.get("temperature", 0.0), messages=messages,
            extra_body=request_extras() or None)
    except Exception as exc:
        raise LLMFailed(f"{type(exc).__name__}: {exc}") from None    # the key is never part of the message
    usage = r.usage
    extra = (usage.model_extra or {}) if usage else {}
    tokens_in, tokens_out = getattr(usage, "prompt_tokens", 0) or 0, getattr(usage, "completion_tokens", 0) or 0
    return Reply(text=r.choices[0].message.content or "", prompt_tokens=tokens_in, completion_tokens=tokens_out,
                 cost_usd=call_cost(extra.get("cost"), tokens_in, tokens_out),
                 provider=(r.model_extra or {}).get("provider") or urlparse(LLM["base_url"]).hostname)


_transport: Callable[[list[dict]], Reply] = _chat
current_agent = ""        # who is asking right now; a recording gives an answer only to the agent it was recorded for


def set_transport(fn: Callable[[list[dict]], Reply] | None) -> None:
    """Replace the network call. Tests use a scripted stand-in, so they cost nothing and need no key."""
    global _transport
    _transport = fn or _chat


def source() -> dict:
    """Who answers the agents: the live model, a recording or a scripted stand-in (agents/replay.py)."""
    describe = getattr(_transport, "describe", None)
    return describe() if describe else {"kind": "live"}


def budget_left(c, user_id: int) -> tuple[bool, dict]:
    """Is there room under every cap? `c` is the user's own session. Returns (yes or no, the numbers)."""
    own = c.execute("SELECT day_usd, month_usd FROM usr.agent_settings WHERE user_id = %s", (user_id,)).fetchone()
    day_cap = min(float(own[0]), LLM_BUDGET["day_per_user"]) if own and own[0] is not None else LLM_BUDGET["day_per_user"]
    month_cap = float(own[1]) if own and own[1] is not None else None
    day, month, tokens = c.execute(
        "SELECT COALESCE(sum(cost_usd) FILTER (WHERE created_at >= date_trunc('day', now())), 0)::float8, "
        "       COALESCE(sum(cost_usd), 0)::float8, "
        "       COALESCE(sum(prompt_tokens + completion_tokens) FILTER (WHERE created_at >= date_trunc('day', now())), 0) "
        "FROM usr.llm_calls WHERE user_id = %s AND created_at >= date_trunc('month', now())", (user_id,)).fetchone()
    everyone = float(c.execute("SELECT app.llm_spend_this_month()").fetchone()[0])
    token_cap = LLM_BUDGET["day_tokens_per_user"]
    numbers = {"day_spent": round(day, 6), "day_cap": day_cap, "month_spent": round(month, 6), "month_cap": month_cap,
               "all_users_month_spent": round(everyone, 6), "all_users_month_cap": LLM_BUDGET["month_all_users"],
               "day_tokens": int(tokens), "day_token_cap": token_cap}
    room = (day < day_cap and (month_cap is None or month < month_cap) and everyone < LLM_BUDGET["month_all_users"]
            and tokens < token_cap)          # the token cap needs no price, so it protects on any service
    return room, numbers


def ask(c, user_id: int, agent: str, messages: list[dict], agent_run_id: int | None = None) -> Reply:
    """One call: check the caps, call the model, store the call. Raises BudgetReached or LLMFailed."""
    room, numbers = budget_left(c, user_id)
    if not room:
        raise BudgetReached(f"LLM spending cap reached: {numbers}")
    started = time.monotonic()
    reply, error = None, None
    global current_agent
    current_agent = agent
    try:
        reply = _transport(messages)
    except LLMFailed as exc:
        error = str(exc)
    c.execute(
        "INSERT INTO usr.llm_calls (user_id, agent_run_id, agent, model, provider, prompt_tokens, completion_tokens, "
        "cost_usd, ms, ok, error) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (user_id, agent_run_id, agent, LLM["model"], reply.provider if reply else None,
         reply.prompt_tokens if reply else 0, reply.completion_tokens if reply else 0,
         reply.cost_usd if reply else 0, int((time.monotonic() - started) * 1000), reply is not None, error))
    if reply is None:
        raise LLMFailed(error)
    return reply


def json_from(text: str) -> dict:
    """The JSON object inside a model's answer (models often wrap it in a code fence or a sentence)."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError("no JSON object in the answer")
    return json.loads(match.group(0))
