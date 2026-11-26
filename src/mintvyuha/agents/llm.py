"""The one place that talks to the LLM (FSD LLM-001 to LLM-010): spending caps, the call itself, and its record.

Every call goes through OpenRouter with the model named in settings.toml. Before each call the caps are
checked; after each call the tokens, cost and time are stored in the user's space.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from mintvyuha.config import LLM, LLM_BUDGET, OPENROUTER_API_KEY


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


def _openrouter(messages: list[dict]) -> Reply:
    if not OPENROUTER_API_KEY:
        raise LLMFailed("OPENROUTER_API_KEY is not set in .env")
    from openai import OpenAI
    client = OpenAI(base_url=LLM["base_url"], api_key=OPENROUTER_API_KEY, timeout=LLM["timeout_seconds"],
                    max_retries=1)     # one retry on a dropped connection, then Hold (the rule tools follow, AGT-012)
    try:
        r = client.chat.completions.create(
            model=LLM["model"], temperature=LLM.get("temperature", 0.0), messages=messages,
            extra_body={"provider": LLM.get("provider", {})})          # routing rules: no data-collecting providers
    except Exception as exc:
        raise LLMFailed(f"{type(exc).__name__}: {exc}") from None    # the key is never part of the message
    usage = r.usage
    extra = (usage.model_extra or {}) if usage else {}
    return Reply(text=r.choices[0].message.content or "",
                 prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                 completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
                 cost_usd=float(extra.get("cost") or 0.0),
                 provider=(r.model_extra or {}).get("provider"))


_transport: Callable[[list[dict]], Reply] = _openrouter


def set_transport(fn: Callable[[list[dict]], Reply] | None) -> None:
    """Replace the network call. Tests use a scripted stand-in, so they cost nothing and need no key."""
    global _transport
    _transport = fn or _openrouter


def budget_left(c, user_id: int) -> tuple[bool, dict]:
    """Is there room under every cap? `c` is the user's own session. Returns (yes or no, the numbers)."""
    own = c.execute("SELECT day_usd, month_usd FROM usr.agent_settings WHERE user_id = %s", (user_id,)).fetchone()
    day_cap = min(float(own[0]), LLM_BUDGET["day_per_user"]) if own and own[0] is not None else LLM_BUDGET["day_per_user"]
    month_cap = float(own[1]) if own and own[1] is not None else None
    day, month = c.execute(
        "SELECT COALESCE(sum(cost_usd) FILTER (WHERE created_at >= date_trunc('day', now())), 0)::float8, "
        "       COALESCE(sum(cost_usd), 0)::float8 "
        "FROM usr.llm_calls WHERE user_id = %s AND created_at >= date_trunc('month', now())", (user_id,)).fetchone()
    everyone = float(c.execute("SELECT app.llm_spend_this_month()").fetchone()[0])
    numbers = {"day_spent": round(day, 6), "day_cap": day_cap, "month_spent": round(month, 6), "month_cap": month_cap,
               "all_users_month_spent": round(everyone, 6), "all_users_month_cap": LLM_BUDGET["month_all_users"]}
    room = day < day_cap and (month_cap is None or month < month_cap) and everyone < LLM_BUDGET["month_all_users"]
    return room, numbers


def ask(c, user_id: int, agent: str, messages: list[dict], agent_run_id: int | None = None) -> Reply:
    """One call: check the caps, call the model, store the call. Raises BudgetReached or LLMFailed."""
    room, numbers = budget_left(c, user_id)
    if not room:
        raise BudgetReached(f"LLM spending cap reached: {numbers}")
    started = time.monotonic()
    reply, error = None, None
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
