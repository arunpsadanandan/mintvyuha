"""Safety net: the package layout, settings and registry load.

Run:  uv run pytest
"""
import importlib
from pathlib import Path

import pytest
import yaml

LAYERS = ["data", "engine", "strategies", "tools", "agents", "graph", "eval", "web"]
SRC = Path(__file__).resolve().parents[1] / "src" / "mintvyuha"


@pytest.mark.parametrize("layer", LAYERS)
def test_layer_imports(layer):
    mod = importlib.import_module(f"mintvyuha.{layer}")
    assert mod.__doc__, f"mintvyuha.{layer} should describe its purpose"


def test_settings_load():
    from mintvyuha.config import LLM, PATHS, SETTINGS
    assert {"llm", "retrieval", "paths", "data"} <= SETTINGS.keys()
    assert LLM["base_url"].startswith("https://")
    for key in ("registry", "kb_dir", "cache_dir", "traces_dir"):
        assert key in PATHS, f"settings.toml [paths] is missing {key}"


def test_registry_is_valid():
    from mintvyuha.config import PATHS
    data = yaml.safe_load(PATHS["registry"].read_text(encoding="utf-8"))
    ids = [v["id"] for v in data["variables"]]
    assert len(ids) == len(set(ids)), "duplicate variable ids"
    for v in data["variables"]:
        assert v["mutability"] in {"immutable", "operator_only", "agent_proposable", "research_only"}
        assert v["approval_tier"] in {0, 1, 2, 3}
        if v["mutability"] == "operator_only":
            assert v["approval_tier"] == 0, f"{v['id']}: operator-only must be tier 0"


def test_framework_never_names_a_specific_strategy():
    """FSD STF-003: only code inside strategies/<key>/ may mention that strategy's key."""
    keys = [p.name for p in (SRC / "strategies").iterdir() if p.is_dir() and not p.name.startswith("_")]
    assert keys, "no strategy packages found"
    offenders = []
    for f in SRC.rglob("*.py"):
        rel = f.relative_to(SRC)
        text = f.read_text(encoding="utf-8")
        for key in keys:
            if rel.parts[:2] != ("strategies", key) and key in text:
                offenders.append(f"{rel} mentions {key}")
    assert offenders == []
