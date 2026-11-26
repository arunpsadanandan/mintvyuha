"""Research memory: indexing, filtered search and per-user partitions (FSD KB-003 to KB-008).

Uses a small stand-in for the embedding model, so no model download is needed. Skipped where Chroma is
not installed (the fast CI run).
"""
import hashlib

import numpy as np
import pytest

from mintvyuha.config import PATHS
from mintvyuha.data import memory

SEEDS = """
- {id: FND-001, type: research_finding, variable_id: any_strategy.threshold, strategy: any_strategy, timeframe: any,
   regime: range, date: 2026-05-31, status: active, evidence_count: 40,
   text: "Raising the score threshold in a range market cut losing trades at demand zones."}
- {id: FND-002, type: research_finding, variable_id: any_strategy.threshold, strategy: any_strategy, timeframe: any,
   regime: trend_up, date: 2026-06-30, status: active, evidence_count: 25,
   text: "In an uptrend a higher score threshold removed winning trades too."}
- {id: OUT-001, type: change_outcome, variable_id: swing.target_r, strategy: all, timeframe: any,
   regime: any, date: 2026-07-15, status: superseded, evidence_count: 12,
   text: "A wider target of three R was tried and later reversed."}
- {id: EVT-001, type: market_event, variable_id: event.macro, strategy: all, timeframe: any,
   regime: any, date: 2026-08-01, status: active, symbol: MARKET,
   text: "Central bank policy day with a sharp fall in bank stocks."}
"""


def word_vectors(texts):
    """Stand-in embedding: each word switches on one of 64 slots. Texts sharing words end up close."""
    out = []
    for text in texts:
        v = np.zeros(64)
        for word in text.lower().replace(".", " ").split():
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % 64] += 1.0
        out.append((v / (np.linalg.norm(v) or 1.0)).tolist())
    return out


def test_seed_records_must_be_complete_and_unique(tmp_path):
    (tmp_path / "a.yaml").write_text("- {id: X-1, type: incident, text: no other fields}\n")
    with pytest.raises(ValueError, match="missing"):
        memory.load_seed_records(tmp_path)
    (tmp_path / "a.yaml").write_text(SEEDS + SEEDS.replace("FND-002", "FND-001"))
    with pytest.raises(ValueError, match="duplicate"):
        memory.load_seed_records(tmp_path)


def test_mmr_prefers_a_different_record_over_a_near_copy():
    query = np.array([1.0, 0.0])
    candidates = np.array([[1.0, 0.05], [1.0, 0.06], [0.8, 0.6]])        # two near-copies and one different
    assert memory._mmr(query, candidates, k=2, lam=0.3) == [0, 2]


@pytest.fixture
def indexed(tmp_path, monkeypatch):
    pytest.importorskip("chromadb")
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "seed.yaml").write_text(SEEDS)
    monkeypatch.setitem(PATHS, "vectordb_dir", tmp_path / "vectordb")
    memory.set_embedder(word_vectors)
    yield kb
    memory.set_embedder(None)


def test_search_before_indexing_says_what_to_run(indexed):
    with pytest.raises(memory.MemoryNotIndexed, match="memory-index"):
        memory.search(None, "score threshold")


def test_search_returns_the_closest_records_with_ids_to_cite(indexed):
    assert memory.index_shared(indexed) == 4
    hits = memory.search(None, "score threshold in a range market", min_similarity=0.1)
    assert hits[0].id == "FND-001" and hits[0].scope == "shared" and hits[0].meta["evidence_count"] == 40
    assert "[FND-001]" in hits[0].cite()


def test_metadata_filters_apply_before_similarity(indexed):
    memory.index_shared(indexed)
    ids = lambda **kw: {h.id for h in memory.search(None, "score threshold target trades", min_similarity=0.0, k=10, **kw)}
    assert ids() == {"FND-001", "FND-002", "EVT-001"}                       # the superseded record is left out
    assert "OUT-001" in ids(include_inactive=True)
    assert ids(regime="range") == {"FND-001", "EVT-001"}                    # "any" records still match
    assert ids(record_type="research_finding", strategy="any_strategy") == {"FND-001", "FND-002"}
    assert ids(variable_id="event.macro") == {"EVT-001"}


def test_rebuilding_the_index_drops_records_that_were_removed(indexed):
    memory.index_shared(indexed)
    (indexed / "seed.yaml").write_text(SEEDS.split("- {id: EVT-001")[0])
    assert memory.index_shared(indexed) == 3
    assert not memory.search(None, "central bank policy day", variable_id="event.macro", min_similarity=0.0)


def test_a_users_records_are_searched_only_for_that_user(indexed):
    memory.index_shared(indexed)
    own = ("OUT-U0001", "Lowering the score threshold for this account was reversed after five losing trades.",
           {"type": "change_outcome", "variable_id": "any_strategy.threshold", "strategy": "any_strategy",
            "timeframe": "any", "regime": "any", "status": "active", "date": "2026-10-01"})
    memory._rebuild(memory.user_collection(7), [own])
    found = lambda user: {(h.id, h.scope) for h in memory.search(user, "score threshold losing trades",
                                                                  min_similarity=0.0, k=10)}
    assert ("OUT-U0001", "user") in found(7)
    assert all(scope == "shared" for _, scope in found(8))                  # another user: shared records only
    assert all(scope == "shared" for _, scope in found(None))
