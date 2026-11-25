"""Safety net: the package layout, settings and registry load.

Run:  uv run pytest
"""
import importlib

import pytest
import yaml

LAYERS = ["data", "engine", "tools", "agents", "graph", "eval"]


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
