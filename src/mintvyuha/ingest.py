"""Kept for the CP 3.1 demo (agent.py, demo.py): builds the shared research memory.

The code now lives in mintvyuha.data.memory.  Run:  python -m mintvyuha.cli memory-index
"""
from mintvyuha.data.memory import index_shared


def build(verbose: bool = True) -> int:
    count = index_shared()
    if verbose:
        print(f"indexed {count} shared records")
    return count


if __name__ == "__main__":
    build()
