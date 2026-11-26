"""Central configuration.

Secrets come from .env (git-ignored, API key only).
Everything else comes from settings.toml (committed).
"""
import os
import tomllib
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]   # mintvyuha -> src -> repo root

with open(ROOT / "settings.toml", "rb") as f:
    SETTINGS = tomllib.load(f)

load_dotenv(ROOT / ".env")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")

LLM = SETTINGS["llm"]
RETRIEVAL = SETTINGS["retrieval"]
AGENTS = SETTINGS["agents"]
LLM_BUDGET = SETTINGS["llm_budget"]
PATHS = {name: ROOT / rel for name, rel in SETTINGS["paths"].items()}


def require_api_key() -> str:
    """Fail fast with a clear message instead of a 401 later."""
    if not OPENROUTER_API_KEY:
        raise SystemExit("Set OPENROUTER_API_KEY in .env (copy .env.example)")
    return OPENROUTER_API_KEY
