"""Kept for the CP 3.1 demo (agent.py, demo.py): search over the shared research memory only.

The code now lives in mintvyuha.data.memory, which also searches the acting user's own records.
"""
from mintvyuha.data.memory import Hit, search

__all__ = ["Hit", "search_memory"]


def search_memory(query: str, **filters) -> list[Hit]:
    return search(None, query, **filters)
