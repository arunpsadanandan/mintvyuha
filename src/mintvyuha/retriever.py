"""Semantic search over the research memory (the Lesson / memory search tool).

Run a quick test:
    uv run python -m mintvyuha.retriever "opening session demand zone losses" --regime range

How a search works
1. Metadata filter first (hard rules): only active records, matching strategy /
   timeframe / regime (or 'any'), optionally a record type or variable.
2. Similarity search: fetch `fetch_k` candidates by cosine similarity of meaning.
3. Drop weak matches below `min_similarity`.
4. MMR (maximal marginal relevance) picks the final `k` so the results are
   relevant AND not near-duplicates of each other.
Every hit carries its record id, so the agent can cite it.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field

import chromadb
import numpy as np

from mintvyuha.config import PATHS, RETRIEVAL
from mintvyuha.ingest import embedding_function


@dataclass
class Hit:
    id: str
    type: str
    similarity: float
    text: str
    meta: dict = field(default_factory=dict)

    def cite(self) -> str:
        m = self.meta
        return (f"[{self.id}] ({self.type}, regime={m.get('regime')}, date={m.get('date')}, "
                f"evidence={m.get('evidence_count')}) {self.text}")


def _collection():
    client = chromadb.PersistentClient(path=str(PATHS["vectordb_dir"]))
    return client.get_collection(RETRIEVAL["collection"], embedding_function=embedding_function())


def _where(record_type, variable_id, strategy, timeframe, regime, include_inactive, symbols=None) -> dict | None:
    """Translate filters into a Chroma `where` clause."""
    clauses = []
    if not include_inactive:
        clauses.append({"status": "active"})
    if record_type:
        clauses.append({"type": {"$in": list(record_type)} if isinstance(record_type, (list, tuple)) else record_type})
    if variable_id:
        clauses.append({"variable_id": variable_id})
    if strategy:
        clauses.append({"strategy": {"$in": [strategy, "all"]}})
    if timeframe:
        clauses.append({"timeframe": {"$in": [timeframe, "any"]}})
    if regime:
        clauses.append({"regime": {"$in": [regime, "any"]}})
    if symbols:
        clauses.append({"symbol": {"$in": list(symbols)}})
    if not clauses:
        return None
    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


def _mmr(query_vec, cand_vecs, k, lam) -> list[int]:
    """Greedy MMR: maximise lam*relevance - (1-lam)*redundancy with already-picked hits."""
    q = query_vec / np.linalg.norm(query_vec)
    c = cand_vecs / np.linalg.norm(cand_vecs, axis=1, keepdims=True)
    relevance = c @ q
    picked: list[int] = []
    while len(picked) < min(k, len(c)):
        best, best_score = None, -1e9
        for i in range(len(c)):
            if i in picked:
                continue
            redundancy = max((c[i] @ c[j] for j in picked), default=0.0)
            score = lam * relevance[i] - (1 - lam) * redundancy
            if score > best_score:
                best, best_score = i, score
        picked.append(best)
    return picked


def search_memory(
    query: str,
    *,
    record_type: str | list[str] | None = None,
    variable_id: str | None = None,
    strategy: str | None = None,
    timeframe: str | None = None,
    regime: str | None = None,
    include_inactive: bool = False,
    symbols: list[str] | None = None,
    k: int | None = None,
    min_similarity: float | None = None,
) -> list[Hit]:
    k = k or RETRIEVAL["k"]
    floor = RETRIEVAL["min_similarity"] if min_similarity is None else min_similarity
    col = _collection()
    res = col.query(
        query_texts=[query],
        n_results=RETRIEVAL["fetch_k"],
        where=_where(record_type, variable_id, strategy, timeframe, regime, include_inactive, symbols),
        include=["documents", "metadatas", "distances", "embeddings"],
    )
    ids, docs = res["ids"][0], res["documents"][0]
    metas, dists, vecs = res["metadatas"][0], res["distances"][0], res["embeddings"][0]
    if not ids:
        return []

    sims = [1.0 - d for d in dists]
    keep = [i for i, s in enumerate(sims) if s >= floor]
    if not keep:
        return []

    query_vec = np.array(embedding_function()([query])[0])
    cand = np.array([vecs[i] for i in keep])
    order = _mmr(query_vec, cand, k, RETRIEVAL["mmr_lambda"])
    return [
        Hit(id=ids[keep[j]], type=metas[keep[j]].get("type", ""), similarity=round(sims[keep[j]], 3),
            text=docs[keep[j]], meta=metas[keep[j]])
        for j in order
    ]


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Search MintVyuha research memory")
    ap.add_argument("query")
    ap.add_argument("--type")
    ap.add_argument("--variable")
    ap.add_argument("--strategy", default="seiden")
    ap.add_argument("--timeframe")
    ap.add_argument("--regime")
    ap.add_argument("--all", action="store_true", help="include superseded/retired records")
    a = ap.parse_args()
    for h in search_memory(a.query, record_type=a.type, variable_id=a.variable, strategy=a.strategy,
                           timeframe=a.timeframe, regime=a.regime, include_inactive=a.all):
        print(f"{h.similarity:.3f}  {h.cite()}\n")
