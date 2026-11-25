"""Strategy registry (FSD STF-004, STF-005): the only way framework code obtains a strategy.

A plug-in is a sub-package of `mintvyuha.strategies` whose `__init__` exposes one object named STRATEGY.
The package name is the strategy key. Nothing here names any particular strategy.
"""
import importlib
import pkgutil

import mintvyuha.strategies as _plugins
from mintvyuha.strategies.base import Strategy, check_contract

_REGISTRY: dict[str, Strategy] = {}


def register(strategy: Strategy) -> None:
    """Add a strategy after checking it against the contract. A key can be registered only once."""
    problems = check_contract(strategy)
    if problems:
        raise ValueError(f"strategy does not meet the contract: {'; '.join(problems)}")
    if _REGISTRY.get(strategy.key, strategy) is not strategy:
        raise ValueError(f"strategy key {strategy.key!r} is already registered")
    _REGISTRY[strategy.key] = strategy


def unregister(key: str) -> None:
    _REGISTRY.pop(key, None)


def get(key: str) -> Strategy:
    if key not in _REGISTRY:
        raise KeyError(f"no strategy registered under {key!r}; known keys: {keys()}")
    return _REGISTRY[key]


def keys() -> list[str]:
    return sorted(_REGISTRY)


def load_plugins() -> list[str]:
    """Import every plug-in package and register its STRATEGY. Returns the registered keys."""
    for module in pkgutil.iter_modules(_plugins.__path__):
        if not module.ispkg:
            continue                                   # base.py and registry.py are framework files
        package = importlib.import_module(f"{_plugins.__name__}.{module.name}")
        strategy = getattr(package, "STRATEGY", None)
        if strategy is None:
            raise ValueError(f"plug-in package {module.name!r} does not expose STRATEGY")
        if strategy.key != module.name:
            raise ValueError(f"plug-in package {module.name!r} declares key {strategy.key!r}; they must match")
        register(strategy)
    return keys()
